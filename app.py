from collections import defaultdict
from functools import wraps

import importlib.util
import pkgutil
import secrets
import werkzeug
from flask import Flask, abort, g, has_app_context, render_template, request, redirect, url_for, flash, Response, send_file, session, jsonify
from flask_sqlalchemy import SQLAlchemy
from itsdangerous import BadSignature, URLSafeTimedSerializer
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from sqlalchemy import Integer, String, cast, func, inspect, literal, text
from sqlalchemy.orm import selectinload
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from werkzeug.security import check_password_hash, generate_password_hash
from PIL import Image, ImageOps, UnidentifiedImageError
import pytesseract
from pytesseract import pytesseract as tesseract_runtime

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
import difflib
import io
import json
import hashlib
import logging
import mimetypes
import math
import os
from pathlib import Path
import re
import tempfile
import unicodedata
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from urllib.request import Request, urlopen
import base64
import hmac
import time
import threading
import uuid
from marketing_media import configured_media_roots, scan_media_roots
from creative_engine import get_status as get_creative_engine_status, get_history as get_creative_job_history, submit_workflow as submit_creative_workflow, list_outputs as list_creative_outputs, save_output_to_media_root
from video_builder import build_slideshow

MAX_VND_AMOUNT = Decimal('9007199254740991')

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
    MAX_CONTENT_LENGTH=8 * 1024 * 1024,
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
        response.headers['Access-Control-Allow-Methods'] = (
            'GET, POST, PUT, PATCH, DELETE, OPTIONS'
        )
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
    'delete_customer', 'users', 'add_user', 'edit_user',
    'toggle_user', 'assign_customer',
    'facebook_import_legacy', 'reminders', 'complete_reminder', 'audit_logs',
    'save_commission_sheet', 'sync_commission_sheet', 'map_commission_employee',
    'override_order_commission', 'save_facebook_webhook_settings',
    'facebook_inbox_sync', 'scan_customer_regions',
    'ai_marketing', 'ai_marketing_generate', 'ai_marketing_review',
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
FACEBOOK_GRAPH_API_VERSION = os.environ.get('FACEBOOK_GRAPH_API_VERSION', 'v27.0')
API_RATE_DELAY = 0.25  # seconds between Facebook API calls
DEFAULT_SYNC_CONVERSATION_LIMIT = 5000
MAX_SYNC_CONVERSATION_LIMIT = 10000
CONVERSATIONS_PER_REQUEST = 25
SYNC_TYPE_FACEBOOK_CUSTOMERS = 'facebook_customers'
SYNC_TYPE_MESSENGER_INBOX = 'messenger_inbox'
SYNC_TYPE_CUSTOMER_REGION_SCAN = 'customer_region_scan'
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
    phone_source_page_id = db.Column(db.String(100), nullable=True)
    phone_source_at = db.Column(db.DateTime, nullable=True)
    notes = db.Column(db.Text, nullable=True)
    page_name = db.Column(db.String(200), nullable=True)
    location = db.Column(db.String(200), nullable=True)
    last_message_date = db.Column(db.DateTime, nullable=True)
    message_excerpt = db.Column(db.Text, nullable=True)
    source = db.Column(db.String(50), default='manual')
    message_count = db.Column(db.Integer, default=0)
    tags = db.Column(db.String(500), nullable=True)
    points = db.Column(db.Integer, nullable=False, default=0)
    assigned_user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    auto_assigned_page_id = db.Column(db.String(100), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    notifications = db.relationship(
        'Notification', back_populates='customer', cascade='all, delete-orphan',
    )
    activities = db.relationship(
        'CustomerActivity',
        backref='customer',
        lazy=True,
        cascade='all, delete-orphan',
    )


class User(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    organization_id = db.Column(db.Integer, db.ForeignKey('organization.id'), nullable=True, index=True, default=default_organization_id)
    username = db.Column(db.String(120), unique=True, nullable=False, index=True)
    full_name = db.Column(db.String(200), nullable=True)
    password_hash = db.Column(db.String(255), nullable=False)
    role = db.Column(db.String(20), nullable=False, default='sales')
    is_active = db.Column(db.Boolean, nullable=False, default=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    last_login_at = db.Column(db.DateTime, nullable=True)
    customers = db.relationship('Customer', backref='assigned_user', lazy=True)
    notifications = db.relationship(
        'Notification', back_populates='recipient', cascade='all, delete-orphan',
    )


class Setting(db.Model):
    __table_args__ = (
        db.UniqueConstraint('organization_id', 'key', name='uq_setting_organization_key'),
    )
    id = db.Column(db.Integer, primary_key=True)
    organization_id = db.Column(db.Integer, db.ForeignKey('organization.id'), nullable=True, index=True, default=default_organization_id)
    key = db.Column(db.String(200), nullable=False)
    value = db.Column(db.Text, nullable=True)
    description = db.Column(db.String(400), nullable=True)


class HanoiSalesDailyRotation(db.Model):
    __tablename__ = 'hanoi_sales_daily_rotation'
    __table_args__ = (
        db.UniqueConstraint(
            'organization_id', 'rotation_date',
            name='uq_hanoi_sales_rotation_day',
        ),
    )
    id = db.Column(db.Integer, primary_key=True)
    organization_id = db.Column(
        db.Integer, db.ForeignKey('organization.id'), nullable=False, index=True,
    )
    rotation_date = db.Column(db.Date, nullable=False, index=True)
    sales_user_id = db.Column(
        db.Integer, db.ForeignKey('user.id'), nullable=False, index=True,
    )
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)


class SyncJob(db.Model):
    id = db.Column(db.String(36), primary_key=True)
    organization_id = db.Column(db.Integer, db.ForeignKey('organization.id'), nullable=True, index=True, default=default_organization_id)
    sync_type = db.Column(db.String(40), nullable=False, default='general')
    status = db.Column(db.String(20), nullable=False, default='queued', index=True)
    message = db.Column(db.Text, nullable=True)
    imported = db.Column(db.Integer, nullable=False, default=0)
    updated = db.Column(db.Integer, nullable=False, default=0)
    progress_current = db.Column(db.Integer, nullable=False, default=0)
    progress_total = db.Column(db.Integer, nullable=False, default=0)
    progress_message = db.Column(db.String(300), nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    started_at = db.Column(db.DateTime, nullable=True)
    finished_at = db.Column(db.DateTime, nullable=True)


class MarketingContentDraft(db.Model):
    """Organization-scoped content awaiting a human review before publication."""
    __tablename__ = 'marketing_content_draft'
    id = db.Column(db.Integer, primary_key=True)
    organization_id = db.Column(
        db.Integer, db.ForeignKey('organization.id'), nullable=False, index=True,
    )
    title = db.Column(db.String(240), nullable=False)
    topic = db.Column(db.String(500), nullable=False)
    body = db.Column(db.Text, nullable=False)
    target_page_ids = db.Column(db.Text, nullable=False, default='[]')
    media_mode = db.Column(db.String(20), nullable=False, default='hybrid')
    media_manifest = db.Column(db.Text, nullable=False, default='[]')
    status = db.Column(db.String(24), nullable=False, default='pending_review', index=True)
    scheduled_at = db.Column(db.DateTime, nullable=True, index=True)
    created_by = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    reviewed_by = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    reviewed_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, index=True)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)


class CreativeAgentJob(db.Model):
    """Organization-scoped, fixed-purpose local image-generation job."""
    __tablename__ = 'creative_agent_job'
    id = db.Column(db.String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    organization_id = db.Column(db.Integer, db.ForeignKey('organization.id'), nullable=False, index=True)
    draft_id = db.Column(db.Integer, db.ForeignKey('marketing_content_draft.id'), nullable=False, index=True)
    brand = db.Column(db.String(20), nullable=False)
    size = db.Column(db.Integer, nullable=False, default=512)
    steps = db.Column(db.Integer, nullable=False, default=20)
    reference_root_index = db.Column(db.Integer, nullable=True)
    reference_relative_path = db.Column(db.String(1000), nullable=True)
    status = db.Column(db.String(20), nullable=False, default='queued', index=True)
    result_path = db.Column(db.String(500), nullable=True)
    video_path = db.Column(db.String(500), nullable=True)
    error_message = db.Column(db.String(500), nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    started_at = db.Column(db.DateTime, nullable=True)
    finished_at = db.Column(db.DateTime, nullable=True)


class MarketingDailyDraftSettings(db.Model):
    """Per-organization opt-in and Vietnam local generation time."""
    __tablename__ = 'marketing_daily_draft_settings'
    id = db.Column(db.Integer, primary_key=True)
    organization_id = db.Column(db.Integer, db.ForeignKey('organization.id'), nullable=False, unique=True, index=True)
    enabled = db.Column(db.Boolean, nullable=False, default=False)
    daily_time = db.Column(db.String(5), nullable=False, default='09:00')
    auto_approve = db.Column(db.Boolean, nullable=False, default=False)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)


class MarketingDailyDraftRun(db.Model):
    """One idempotent daily AI draft attempt per organization and Vietnam date."""
    __tablename__ = 'marketing_daily_draft_run'
    __table_args__ = (
        db.UniqueConstraint('organization_id', 'local_date', name='uq_marketing_daily_run_org_date'),
    )
    id = db.Column(db.Integer, primary_key=True)
    organization_id = db.Column(db.Integer, db.ForeignKey('organization.id'), nullable=False, index=True)
    local_date = db.Column(db.Date, nullable=False)
    status = db.Column(db.String(20), nullable=False, default='running', index=True)
    message = db.Column(db.String(500), nullable=True)
    draft_id = db.Column(db.Integer, db.ForeignKey('marketing_content_draft.id'), nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    finished_at = db.Column(db.DateTime, nullable=True)


class CustomerRegionScanCursor(db.Model):
    __tablename__ = 'customer_region_scan_cursor'
    __table_args__ = (
        db.UniqueConstraint('organization_id', name='uq_customer_region_scan_org'),
    )
    id = db.Column(db.Integer, primary_key=True)
    organization_id = db.Column(db.Integer, db.ForeignKey('organization.id'), nullable=False, index=True)
    last_customer_id = db.Column(db.Integer, nullable=False, default=0)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)


class FacebookSyncCursor(db.Model):
    __table_args__ = (
        db.UniqueConstraint(
            'organization_id', 'page_id', 'conversation_id',
            name='uq_facebook_sync_cursor_conversation',
        ),
    )
    id = db.Column(db.Integer, primary_key=True)
    organization_id = db.Column(db.Integer, db.ForeignKey('organization.id'), nullable=False, index=True)
    page_id = db.Column(db.String(100), nullable=False)
    conversation_id = db.Column(db.String(200), nullable=False)
    last_message_id = db.Column(db.String(200), nullable=True)
    last_message_at = db.Column(db.DateTime, nullable=True)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)


class FacebookPageSyncState(db.Model):
    __tablename__ = 'facebook_page_sync_state'
    __table_args__ = (
        db.UniqueConstraint(
            'organization_id', 'page_id',
            name='uq_facebook_page_sync_state',
        ),
    )
    id = db.Column(db.Integer, primary_key=True)
    organization_id = db.Column(db.Integer, db.ForeignKey('organization.id'), nullable=False, index=True)
    page_id = db.Column(db.String(100), nullable=False, index=True)
    latest_conversation_id = db.Column(db.String(200), nullable=True)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)


class FacebookInboxPage(db.Model):
    __tablename__ = 'facebook_inbox_page'
    __table_args__ = (
        db.UniqueConstraint('organization_id', 'page_id', name='uq_facebook_inbox_page'),
    )
    id = db.Column(db.Integer, primary_key=True)
    organization_id = db.Column(db.Integer, db.ForeignKey('organization.id'), nullable=False, index=True)
    page_id = db.Column(db.String(100), nullable=False, index=True)
    page_name = db.Column(db.String(200), nullable=False)
    assigned_user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True, index=True)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)


class FacebookInboxConversation(db.Model):
    __tablename__ = 'facebook_inbox_conversation'
    __table_args__ = (
        db.UniqueConstraint(
            'organization_id', 'page_id', 'conversation_id',
            name='uq_facebook_inbox_conversation',
        ),
    )
    id = db.Column(db.Integer, primary_key=True)
    organization_id = db.Column(db.Integer, db.ForeignKey('organization.id'), nullable=False, index=True)
    page_id = db.Column(db.String(100), nullable=False, index=True)
    page_name = db.Column(db.String(200), nullable=False)
    conversation_id = db.Column(db.String(200), nullable=False)
    customer_id = db.Column(db.Integer, db.ForeignKey('customer.id'), nullable=True, index=True)
    participant_id = db.Column(db.String(100), nullable=True, index=True)
    participant_name = db.Column(db.String(200), nullable=False, default='Khách hàng Facebook')
    last_message_at = db.Column(db.DateTime, nullable=True, index=True)
    last_message_text = db.Column(db.Text, nullable=True)
    status = db.Column(db.String(20), nullable=False, default='open', index=True)
    is_unread = db.Column(db.Boolean, nullable=False, default=False, index=True)
    labels = db.Column(db.Text, nullable=False, default='[]')
    history_synced = db.Column(db.Boolean, nullable=False, default=False)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, index=True)
    customer = db.relationship('Customer')


class FacebookInboxMessage(db.Model):
    __tablename__ = 'facebook_inbox_message'
    __table_args__ = (
        db.UniqueConstraint(
            'organization_id', 'page_id', 'external_message_id',
            name='uq_facebook_inbox_message',
        ),
    )
    id = db.Column(db.Integer, primary_key=True)
    organization_id = db.Column(db.Integer, db.ForeignKey('organization.id'), nullable=False, index=True)
    page_id = db.Column(db.String(100), nullable=False, index=True)
    inbox_conversation_id = db.Column(
        db.Integer, db.ForeignKey('facebook_inbox_conversation.id'), nullable=False, index=True,
    )
    external_message_id = db.Column(db.String(200), nullable=False)
    sender_id = db.Column(db.String(100), nullable=True)
    sender_name = db.Column(db.String(200), nullable=True)
    direction = db.Column(db.String(20), nullable=False)
    message_text = db.Column(db.Text, nullable=True)
    attachments = db.Column(db.Text, nullable=False, default='[]')
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, index=True)
    conversation = db.relationship('FacebookInboxConversation')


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
    deposit_amount = db.Column(db.Float, nullable=False, default=0)
    paid_amount = db.Column(db.Float, nullable=False, default=0)
    sales_user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True, index=True)
    commission_override = db.Column(db.Float, nullable=True)
    commission_override_reason = db.Column(db.String(400), nullable=True)
    commission_override_by = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    commission_override_at = db.Column(db.DateTime, nullable=True)
    points_awarded = db.Column(db.Integer, nullable=False, default=0)
    production_sent_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    customer = db.relationship('Customer', backref=db.backref('orders', lazy=True))
    sales_user = db.relationship('User', foreign_keys=[sales_user_id])
    commission_override_user = db.relationship('User', foreign_keys=[commission_override_by])
    payment = db.relationship('OrderPayment', back_populates='order', uselist=False)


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


class OrderPayment(db.Model):
    __tablename__ = 'order_payment'

    id = db.Column(db.Integer, primary_key=True)
    order_id = db.Column(db.Integer, db.ForeignKey('order.id'), nullable=False, unique=True, index=True)
    organization_id = db.Column(db.Integer, db.ForeignKey('organization.id'), nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    order_code = db.Column(db.BigInteger, unique=True, nullable=False, index=True)
    public_token = db.Column(db.String(64), unique=True, nullable=True, index=True)
    amount = db.Column(db.Integer, nullable=False)
    payment_method = db.Column(db.String(20), nullable=False, default='payos')
    status = db.Column(db.String(20), nullable=False, default='pending', index=True)
    checkout_url = db.Column(db.Text, nullable=True)
    qr_code = db.Column(db.Text, nullable=True)
    provider_payload = db.Column(db.Text, nullable=True)
    paid_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    installment = db.Column(db.String(20), nullable=False, default='full', server_default='full')
    order = db.relationship('Order', back_populates='payment')
    organization = db.relationship('Organization')
    user = db.relationship('User')


class Notification(db.Model):
    __tablename__ = 'crm_notification'

    id = db.Column(db.Integer, primary_key=True)
    organization_id = db.Column(db.Integer, db.ForeignKey('organization.id'), nullable=False, index=True)
    recipient_user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False, index=True)
    customer_id = db.Column(db.Integer, db.ForeignKey('customer.id', ondelete='CASCADE'), nullable=False, index=True)
    event_type = db.Column(db.String(40), nullable=False)
    title = db.Column(db.String(150), nullable=False)
    message = db.Column(db.String(500), nullable=False)
    target_url = db.Column(db.String(500), nullable=False)
    is_read = db.Column(db.Boolean, nullable=False, default=False, index=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, index=True)
    customer = db.relationship('Customer', back_populates='notifications')
    recipient = db.relationship('User', back_populates='notifications')


def add_customer_notification(customer, event_type, title, message, target_url=None):
    organization_id = customer.organization_id or active_organization_id()
    if not organization_id or not customer.id:
        return

    recipients = User.query.filter_by(
        organization_id=organization_id,
        is_active=True,
        role='admin',
    ).all()
    if customer.assigned_user_id:
        assigned_user = User.query.filter_by(
            id=customer.assigned_user_id,
            organization_id=organization_id,
            is_active=True,
            role='sales',
        ).first()
        if assigned_user:
            recipients.append(assigned_user)

    notification_url = target_url or f'/customers/{customer.id}'
    for recipient in recipients:
        db.session.add(Notification(
            organization_id=organization_id,
            recipient_user_id=recipient.id,
            customer_id=customer.id,
            event_type=event_type,
            title=title,
            message=message,
            target_url=notification_url,
        ))


def customer_profile_snapshot(customer, include_notes=False):
    fields = (
        'name', 'first_name', 'last_name', 'facebook_id', 'email',
        'phone', 'location', 'tags', 'gender', 'locale', 'profile_pic',
    )
    if include_notes:
        fields += ('notes',)
    return tuple(getattr(customer, field) or '' for field in fields)


def notify_customer_profile_update(customer, previous_snapshot, include_notes=False):
    if previous_snapshot != customer_profile_snapshot(customer, include_notes=include_notes):
        add_customer_notification(
            customer,
            'customer_updated',
            'Thông tin khách hàng được cập nhật',
            f'{customer.name} vừa được cập nhật thông tin.',
        )


def add_payment_notification(order, previous_paid_amount, current_paid_amount):
    previous_paid_amount = previous_paid_amount or 0
    current_paid_amount = current_paid_amount or 0
    if current_paid_amount <= previous_paid_amount or current_paid_amount <= 0:
        return

    received_amount = current_paid_amount - previous_paid_amount
    is_fully_paid = current_paid_amount >= (order.total_amount or 0)
    if is_fully_paid:
        event_type = 'payment_success'
        title = 'Khách hàng thanh toán thành công'
        message = (
            f'{order.customer.name} đã thanh toán đủ đơn {order.code}; '
            f'ghi nhận thêm {received_amount:,.0f} đ.'
        )
    else:
        event_type = 'deposit_success'
        title = 'Khách hàng đặt cọc thành công'
        message = (
            f'{order.customer.name} đã đặt cọc {received_amount:,.0f} đ '
            f'cho đơn {order.code}.'
        )
    add_customer_notification(
        order.customer,
        event_type,
        title,
        message,
        target_url=f'/orders/{order.id}',
    )


def number_to_vietnamese_words(amount):
    amount = int(amount)
    if amount == 0:
        return 'không'
    if amount < 0:
        return f'âm {number_to_vietnamese_words(-amount)}'

    digits = ('không', 'một', 'hai', 'ba', 'bốn', 'năm', 'sáu', 'bảy', 'tám', 'chín')
    groups = []
    while amount:
        groups.append(amount % 1000)
        amount //= 1000

    parts = []
    for group_index in range(len(groups) - 1, -1, -1):
        group = groups[group_index]
        if group == 0:
            continue

        hundreds = group // 100
        tens = (group // 10) % 10
        units = group % 10
        words = []
        if hundreds or (parts and group < 100):
            words.extend((digits[hundreds], 'trăm'))

        if tens > 1:
            words.extend((digits[tens], 'mươi'))
            if units == 1:
                words.append('mốt')
            elif units == 4:
                words.append('tư')
            elif units == 5:
                words.append('lăm')
            elif units:
                words.append(digits[units])
        elif tens == 1:
            words.append('mười')
            if units == 5:
                words.append('lăm')
            elif units:
                words.append(digits[units])
        elif units:
            if hundreds or (parts and group < 100):
                words.append('lẻ')
            words.append(digits[units])

        scale_parts = []
        scale_prefix = ('', 'nghìn', 'triệu')[group_index % 3]
        if scale_prefix:
            scale_parts.append(scale_prefix)
        scale_parts.extend(['tỷ'] * (group_index // 3))
        words.extend(scale_parts)
        parts.append(' '.join(words))

    return ' '.join(parts)


def notification_speech_text(notification):
    if notification.event_type not in {'payment_success', 'deposit_success'}:
        return None

    amount_match = re.search(r'(?<!\d)(\d[\d,]*)\s*đ\b', notification.message, re.IGNORECASE)
    if not amount_match:
        app.logger.warning(
            'Could not extract payment amount for notification %s',
            notification.id,
        )
        return None

    amount = int(amount_match.group(1).replace(',', ''))
    event = 'đã thanh toán thành công' if notification.event_type == 'payment_success' else 'đã đặt cọc thành công'
    return (
        f'{notification.customer.name} {event}. '
        f'Số tiền {number_to_vietnamese_words(amount)} đồng.'
    )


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


class CustomerActivity(db.Model):
    __tablename__ = 'customer_activity'

    id = db.Column(db.Integer, primary_key=True)
    organization_id = db.Column(
        db.Integer, db.ForeignKey('organization.id'), nullable=False, index=True,
    )
    customer_id = db.Column(
        db.Integer, db.ForeignKey('customer.id'), nullable=False, index=True,
    )
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False, index=True)
    activity_type = db.Column(db.String(20), nullable=False)
    channel = db.Column(db.String(20), nullable=False)
    note = db.Column(db.Text, nullable=True)
    status = db.Column(db.String(20), nullable=False, default='completed')
    started_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    ended_at = db.Column(db.DateTime, nullable=True)
    duration_seconds = db.Column(db.Integer, nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)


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


def record_audit(
    action, resource_type, resource_id=None, details=None,
    organization_id=None, actor_user_id=None,
):
    """Queue a non-sensitive audit event in the same transaction as a mutation."""
    try:
        ip_address = (request.remote_addr or '')[:64]
    except RuntimeError:
        ip_address = None
    user = current_user()
    db.session.add(AuditLog(
        organization_id=organization_id if organization_id is not None else active_organization_id(),
        actor_user_id=(
            actor_user_id if actor_user_id is not None
            else user.id if user else None
        ),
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
        'phone_source_page_id': 'VARCHAR(100)',
        'phone_source_at': 'TIMESTAMP',
        'auto_assigned_page_id': 'VARCHAR(100)',
    }
    for column_name, column_type in new_columns.items():
        if column_name not in columns:
            db.session.execute(text(f'ALTER TABLE customer ADD COLUMN {column_name} {column_type}'))
    db.session.commit()


def ensure_creative_agent_job_columns(engine=None):
    """Add optional reference-image fields to existing Agent job tables."""
    engine = engine or db.engine
    if 'creative_agent_job' not in inspect(engine).get_table_names():
        return
    columns = {column['name'] for column in inspect(engine).get_columns('creative_agent_job')}
    with engine.begin() as connection:
        if 'reference_root_index' not in columns:
            connection.execute(text(
                'ALTER TABLE creative_agent_job ADD COLUMN reference_root_index INTEGER'
            ))
        if 'reference_relative_path' not in columns:
            connection.execute(text(
                'ALTER TABLE creative_agent_job ADD COLUMN reference_relative_path VARCHAR(1000)'
            ))


def ensure_marketing_automation_columns(engine=None):
    """Add opt-in automatic approval and generated-video tracking fields."""
    engine = engine or db.engine
    tables = set(inspect(engine).get_table_names())
    with engine.begin() as connection:
        if 'marketing_daily_draft_settings' in tables:
            columns = {column['name'] for column in inspect(engine).get_columns('marketing_daily_draft_settings')}
            if 'auto_approve' not in columns:
                connection.execute(text(
                    'ALTER TABLE marketing_daily_draft_settings ADD COLUMN auto_approve BOOLEAN NOT NULL DEFAULT FALSE'
                ))
        if 'creative_agent_job' in tables:
            columns = {column['name'] for column in inspect(engine).get_columns('creative_agent_job')}
            if 'video_path' not in columns:
                connection.execute(text(
                    'ALTER TABLE creative_agent_job ADD COLUMN video_path VARCHAR(500)'
                ))


def ensure_sync_job_columns(engine=None):
    engine = engine or db.engine
    columns = {column['name'] for column in inspect(engine).get_columns('sync_job')}
    new_columns = {
        'progress_current': 'INTEGER NOT NULL DEFAULT 0',
        'progress_total': 'INTEGER NOT NULL DEFAULT 0',
        'progress_message': 'VARCHAR(300)',
        'sync_type': "VARCHAR(40) NOT NULL DEFAULT 'general'",
    }
    with engine.begin() as connection:
        for column_name, column_type in new_columns.items():
            if column_name not in columns:
                connection.execute(text(
                    f'ALTER TABLE sync_job ADD COLUMN {column_name} {column_type}'
                ))
        connection.execute(text(
            'UPDATE sync_job SET sync_type = :sync_type '
            'WHERE sync_type = :default_type AND ('
            'message LIKE :messenger_prefix OR '
            'progress_message LIKE :messenger_prefix)'
        ), {
            'sync_type': SYNC_TYPE_MESSENGER_INBOX,
            'default_type': 'general',
            'messenger_prefix': 'Đồng bộ hộp thư Messenger%',
        })


def ensure_facebook_page_sync_state_columns(engine=None):
    engine = engine or db.engine
    inspector = inspect(engine)
    if 'facebook_page_sync_state' not in inspector.get_table_names():
        return

    columns = {
        column['name']
        for column in inspector.get_columns('facebook_page_sync_state')
    }
    legacy_column = 'last_conversation_id'
    current_column = 'latest_conversation_id'
    with engine.begin() as connection:
        if legacy_column in columns and current_column not in columns:
            connection.execute(text(
                'ALTER TABLE facebook_page_sync_state '
                'RENAME COLUMN last_conversation_id TO latest_conversation_id'
            ))
        elif legacy_column in columns and current_column in columns:
            connection.execute(text(
                'UPDATE facebook_page_sync_state '
                'SET latest_conversation_id = COALESCE('
                'latest_conversation_id, last_conversation_id)'
            ))
        elif current_column not in columns:
            connection.execute(text(
                'ALTER TABLE facebook_page_sync_state '
                'ADD COLUMN latest_conversation_id VARCHAR(200)'
            ))


def ensure_facebook_inbox_page_assignment_columns(engine=None):
    engine = engine or db.engine
    inspector = inspect(engine)
    if 'facebook_inbox_page' not in inspector.get_table_names():
        return

    columns = {
        column['name']
        for column in inspector.get_columns('facebook_inbox_page')
    }
    if 'assigned_user_id' not in columns:
        with engine.begin() as connection:
            connection.execute(text(
                'ALTER TABLE facebook_inbox_page '
                'ADD COLUMN assigned_user_id INTEGER REFERENCES "user"(id)'
            ))


def ensure_facebook_inbox_conversation_history_column(engine=None):
    engine = engine or db.engine
    inspector = inspect(engine)
    if 'facebook_inbox_conversation' not in inspector.get_table_names():
        return

    columns = {
        column['name']
        for column in inspector.get_columns('facebook_inbox_conversation')
    }
    if 'history_synced' not in columns:
        with engine.begin() as connection:
            connection.execute(text(
                'ALTER TABLE facebook_inbox_conversation '
                'ADD COLUMN history_synced BOOLEAN NOT NULL DEFAULT FALSE'
            ))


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


def normalized_customer_phone_expression():
    phone = func.coalesce(Customer.phone, '')
    if db.engine.dialect.name == 'postgresql':
        return func.regexp_replace(phone, '[^0-9]', '', 'g')
    for separator in (' ', '-', '+', '(', ')', '.', '/', '\\', '\t', '\r', '\n', '\u00a0'):
        phone = func.replace(phone, separator, '')
    return phone


@app.route('/notifications')
def notification_feed():
    user = current_user()
    organization_id = user.organization_id or active_organization_id()
    notifications = Notification.query.filter_by(
        recipient_user_id=user.id,
        organization_id=organization_id,
    ).order_by(Notification.created_at.desc(), Notification.id.desc()).limit(20).all()
    unread_count = Notification.query.filter_by(
        recipient_user_id=user.id,
        organization_id=organization_id,
        is_read=False,
    ).count()
    return {
        'notifications': [{
            'id': notification.id,
            'event_type': notification.event_type,
            'title': notification.title,
            'message': notification.message,
            'speech_text': notification_speech_text(notification),
            'target_url': notification.target_url,
            'is_read': notification.is_read,
            'created_at': notification.created_at.strftime('%Y-%m-%dT%H:%M:%SZ'),
        } for notification in notifications],
        'unread_count': unread_count,
    }


@app.route('/notifications/<int:notification_id>/read', methods=['POST'])
def mark_notification_read(notification_id):
    user = current_user()
    notification = Notification.query.filter_by(
        id=notification_id,
        recipient_user_id=user.id,
        organization_id=user.organization_id or active_organization_id(),
    ).first_or_404()
    notification.is_read = True
    db.session.commit()
    return {'ok': True}


@app.route('/notifications/read-all', methods=['POST'])
def mark_all_notifications_read():
    user = current_user()
    Notification.query.filter_by(
        recipient_user_id=user.id,
        organization_id=user.organization_id or active_organization_id(),
        is_read=False,
    ).update({'is_read': True}, synchronize_session=False)
    db.session.commit()
    return {'ok': True}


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
    organization_id = active_organization_id()
    rotation_setting = Setting.query.filter_by(
        organization_id=organization_id,
        key=HANOI_SALES_ROTATION_SETTING_KEY,
    ).first()
    rotation_config = parse_hanoi_sales_rotation(rotation_setting)
    rotation_users = visible_user_query().filter(
        User.role == 'sales',
        User.is_active.is_(True),
    ).order_by(
        func.coalesce(User.full_name, User.username),
        User.username,
    ).all()
    return render_template(
        'users.html',
        users=visible_user_query().order_by(User.role, User.username).all(),
        hanoi_rotation_sales=rotation_users,
        hanoi_rotation_user_ids=(
            rotation_config['user_ids'] if rotation_config else []
        ),
        hanoi_rotation_enabled=bool(
            rotation_config and len(rotation_config['user_ids']) >= 2
        ),
        hanoi_rotation_start_date=(
            rotation_config['start_date'] if rotation_config else None
        ),
    )


@app.route('/admin/sales/hanoi-rotation', methods=['POST'])
@admin_required
def save_hanoi_sales_rotation():
    organization_id = active_organization_id()
    setting = Setting.query.filter_by(
        organization_id=organization_id,
        key=HANOI_SALES_ROTATION_SETTING_KEY,
    ).with_for_update().first()
    action = request.form.get('rotation_action') or 'save'
    if action == 'disable':
        if setting:
            setting.value = json.dumps({
                'user_ids': [],
                'start_date': hanoi_local_date().isoformat(),
            })
        record_audit(
            'sales.hanoi_rotation.disable',
            'Setting',
            setting.id if setting else None,
            {'enabled': False},
            organization_id=organization_id,
        )
        db.session.commit()
        flash('Đã tắt luân phiên Sales Hà Nội.', 'success')
        return redirect(url_for('users'))

    raw_user_ids = request.form.getlist('hanoi_sales_user_ids')
    if (
        len(raw_user_ids) < 2
        or len(raw_user_ids) > 20
        or any(
            not value.isascii() or not value.isdecimal() or len(value) > 10
            for value in raw_user_ids
        )
    ):
        flash('Chọn từ 2 đến 20 Sales đang hoạt động để luân phiên.', 'danger')
        return redirect(url_for('users'))
    user_ids = [int(value) for value in raw_user_ids]
    if len(set(user_ids)) != len(user_ids):
        flash('Danh sách Sales bị trùng. Vui lòng chọn lại.', 'danger')
        return redirect(url_for('users'))
    selected_users = visible_user_query().filter(
        User.id.in_(user_ids),
        User.role == 'sales',
        User.is_active.is_(True),
    ).all()
    if len(selected_users) != len(user_ids):
        flash('Có Sales không hợp lệ hoặc đã bị khóa. Vui lòng chọn lại.', 'danger')
        return redirect(url_for('users'))

    current_config = parse_hanoi_sales_rotation(setting)
    same_roster = current_config and current_config['user_ids'] == user_ids
    today = hanoi_local_date()
    if same_roster:
        start_date = current_config['start_date']
    else:
        todays_rotation = HanoiSalesDailyRotation.query.filter_by(
            organization_id=organization_id,
            rotation_date=today,
        ).first()
        start_date = today + timedelta(days=1) if todays_rotation else today
    value = json.dumps({
        'user_ids': user_ids,
        'start_date': start_date.isoformat(),
    })
    if setting:
        setting.value = value
        setting.description = 'Sales luân phiên nhận khách Facebook mới tại Hà Nội'
    else:
        setting = Setting(
            organization_id=organization_id,
            key=HANOI_SALES_ROTATION_SETTING_KEY,
            value=value,
            description='Sales luân phiên nhận khách Facebook mới tại Hà Nội',
        )
        db.session.add(setting)
        db.session.flush()
    record_audit(
        'sales.hanoi_rotation.update',
        'Setting',
        setting.id,
        {
            'user_ids': user_ids,
            'start_date': start_date.isoformat(),
        },
        organization_id=organization_id,
    )
    db.session.commit()
    flash(
        f'Đã lưu nhóm Sales luân phiên Hà Nội, bắt đầu từ '
        f'{start_date.strftime("%d/%m/%Y")}.',
        'success',
    )
    return redirect(url_for('users'))


@app.route('/admin/users/add', methods=['POST'])
@admin_required
def add_user():
    username = (request.form.get('username') or '').strip().lower()
    full_name = (request.form.get('full_name') or '').strip()
    password = request.form.get('password') or ''
    if not full_name or len(full_name) > 200 or not username or len(password) < 8:
        flash('Tên Sales, tên đăng nhập và mật khẩu tối thiểu 8 ký tự là bắt buộc.', 'danger')
    elif User.query.filter_by(username=username).first():
        flash('Tên đăng nhập đã tồn tại.', 'warning')
    else:
        user = User(
            username=username, full_name=full_name,
            password_hash=generate_password_hash(password), role='sales',
            organization_id=active_organization_id(),
        )
        db.session.add(user)
        db.session.flush()
        record_audit('user.create', 'User', user.id, {
            'role': user.role,
            'username': user.username,
            'full_name': user.full_name,
        })
        db.session.commit()
        flash('Đã tạo tài khoản Sales.', 'success')
    return redirect(url_for('users'))


@app.route('/admin/users/<int:user_id>/edit', methods=['GET', 'POST'])
@admin_required
def edit_user(user_id):
    user = visible_user_query().filter(
        User.id == user_id,
        User.role == 'sales',
    ).first_or_404()
    form = {
        'username': user.username,
        'full_name': user.full_name or '',
        'is_active': '1' if user.is_active else '0',
    }

    if request.method == 'POST':
        form.update({
            'username': (request.form.get('username') or '').strip().lower(),
            'full_name': (request.form.get('full_name') or '').strip(),
            'is_active': request.form.get('is_active') or '',
        })
        password = request.form.get('password') or ''
        password_confirmation = request.form.get('password_confirmation') or ''
        if (
            not form['username']
            or len(form['username']) > 120
            or not form['full_name']
            or len(form['full_name']) > 200
            or form['is_active'] not in {'0', '1'}
            or (password and len(password) < 12)
        ):
            flash(
                'Kiểm tra tên đăng nhập, tên Sales, trạng thái và mật khẩu '
                '(mật khẩu mới cần ít nhất 12 ký tự).',
                'danger',
            )
            return render_template('edit_user.html', user=user, form=form), 400
        if bool(password) != bool(password_confirmation) or password != password_confirmation:
            flash('Mật khẩu mới và phần xác nhận không khớp.', 'danger')
            return render_template('edit_user.html', user=user, form=form), 400

        duplicate = User.query.filter(
            func.lower(User.username) == form['username'],
            User.id != user.id,
        ).first()
        if duplicate:
            flash('Tên đăng nhập đã được sử dụng.', 'danger')
            return render_template('edit_user.html', user=user, form=form), 400

        username_changed = user.username != form['username']
        full_name_changed = user.full_name != form['full_name']
        active_changed = user.is_active != (form['is_active'] == '1')
        password_changed = bool(password)
        if not any((
            username_changed,
            full_name_changed,
            active_changed,
            password_changed,
        )):
            flash('Không có thông tin nào thay đổi.', 'info')
            return render_template('edit_user.html', user=user, form=form)

        previous_username = user.username
        user.username = form['username']
        user.full_name = form['full_name']
        user.is_active = form['is_active'] == '1'
        if password_changed:
            user.password_hash = generate_password_hash(password)
        if password_changed or username_changed:
            LoginThrottle.query.filter(
                func.lower(LoginThrottle.username).in_({
                    previous_username.lower(),
                    form['username'],
                }),
            ).delete(synchronize_session=False)
        record_audit('user.account_update', 'User', user.id, {
            'username_changed': username_changed,
            'full_name_changed': full_name_changed,
            'is_active_changed': active_changed,
            'is_active': user.is_active,
            'password_changed': password_changed,
        }, organization_id=user.organization_id)
        try:
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            flash('Tên đăng nhập đã được sử dụng.', 'danger')
            return render_template('edit_user.html', user=user, form=form), 400

        flash('Đã cập nhật tài khoản Sales.', 'success')
        return redirect(url_for('users'))

    return render_template('edit_user.html', user=user, form=form)


@app.route('/admin/users/<int:user_id>/name', methods=['POST'])
@admin_required
def update_user_name(user_id):
    user = visible_user_query().filter(User.id == user_id).first_or_404()
    full_name = (request.form.get('full_name') or '').strip()
    if user.role != 'sales':
        flash('Chỉ có thể chỉnh sửa tên tài khoản Sales.', 'warning')
    elif not full_name or len(full_name) > 200:
        flash('Tên Sales là bắt buộc và không được vượt quá 200 ký tự.', 'danger')
    else:
        previous_name = user.full_name
        user.full_name = full_name
        record_audit('user.name_change', 'User', user.id, {
            'previous_full_name': previous_name,
            'full_name': full_name,
        })
        db.session.commit()
        flash('Đã cập nhật tên Sales.', 'success')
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
        customer.auto_assigned_page_id = None
        record_audit('customer.assign', 'Customer', customer.id, {'assigned_user_id': user.id if user else None})
        db.session.commit()
        flash('Đã cập nhật Sales phụ trách.', 'success')
    return redirect(url_for('customer_detail', c_id=customer.id))


@app.route('/customers/assign-bulk', methods=['POST'])
@admin_required
def assign_customers_bulk():
    raw_customer_ids = request.form.getlist('customer_ids')
    if not raw_customer_ids or len(raw_customer_ids) > 500:
        flash('Vui lòng chọn từ 1 đến 500 khách hàng để phân công.', 'warning')
        return redirect(url_for('customers'))
    if any(
        not value.isascii() or not value.isdecimal() or len(value) > 10
        for value in raw_customer_ids
    ):
        flash('Danh sách khách hàng không hợp lệ.', 'danger')
        return redirect(url_for('customers'))

    customer_ids = [int(value) for value in raw_customer_ids]
    if any(customer_id < 1 or customer_id > 2_147_483_647 for customer_id in customer_ids):
        flash('Danh sách khách hàng không hợp lệ.', 'danger')
        return redirect(url_for('customers'))
    if len(set(customer_ids)) != len(customer_ids):
        flash('Danh sách khách hàng bị trùng. Vui lòng chọn lại.', 'danger')
        return redirect(url_for('customers'))

    raw_user_id = request.form.get('assigned_user_id', '')
    user = None
    if raw_user_id:
        if (
            not raw_user_id.isascii()
            or not raw_user_id.isdecimal()
            or len(raw_user_id) > 10
            or int(raw_user_id) > 2_147_483_647
        ):
            flash('Sales được chọn không hợp lệ.', 'danger')
            return redirect(url_for('customers'))
        user = visible_user_query().filter(
            User.id == int(raw_user_id),
            User.role == 'sales',
            User.is_active.is_(True),
        ).first()
        if not user:
            flash('Sales được chọn không hợp lệ hoặc đã bị khóa.', 'danger')
            return redirect(url_for('customers'))

    customers_to_assign = visible_customer_query().filter(
        Customer.id.in_(customer_ids),
    ).all()
    if len(customers_to_assign) != len(customer_ids):
        flash('Một số khách hàng không tồn tại hoặc ngoài phạm vi tổ chức.', 'danger')
        return redirect(url_for('customers'))

    for customer in customers_to_assign:
        customer.assigned_user_id = user.id if user else None
        customer.auto_assigned_page_id = None
    record_audit('customer.bulk_assign', 'Customer', details={
        'customer_ids': customer_ids,
        'assigned_user_id': user.id if user else None,
    })
    db.session.commit()
    action = f'cho {user.username}' if user else 'bỏ phân công'
    flash(f'Đã {action} {len(customers_to_assign)} khách hàng.', 'success')
    return redirect(url_for(
        'customers',
        q=request.form.get('q', ''),
        sort=request.form.get('sort', 'newest'),
        page=max(request.form.get('page', 1, type=int), 1),
    ))


def ensure_sales_group_columns():
    columns = {column['name'] for column in inspect(db.engine).get_columns('sales_group')}
    if 'zalo_url' not in columns:
        db.session.execute(text('ALTER TABLE sales_group ADD COLUMN zalo_url TEXT'))
        db.session.commit()


def ensure_user_columns(engine=None):
    engine = engine or db.engine
    columns = {column['name'] for column in inspect(engine).get_columns('user')}
    new_columns = {
        'role': "TEXT DEFAULT 'sales'",
        'is_active': 'BOOLEAN DEFAULT 1',
        'last_login_at': 'DATETIME',
        'full_name': 'VARCHAR(200)',
    }
    with engine.begin() as connection:
        for column_name, column_type in new_columns.items():
            if column_name not in columns:
                connection.execute(text(
                    f'ALTER TABLE "user" ADD COLUMN {column_name} {column_type}'
                ))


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
        request.endpoint in {
            'login', 'index', 'static', 'healthz', 'readyz',
            'customer_order_payment', 'payos_webhook', 'facebook_webhook',
        }
        or (request.endpoint or '').startswith('api_')
    ):
        return None
    user = current_user()
    if not user or not user.is_active:
        session.clear()
        return redirect(url_for('login', next=request.full_path))
    if request.endpoint in ADMIN_ENDPOINTS and user.role != 'admin':
        return 'Bạn không có quyền thực hiện thao tác này.', 403
    if request.method in {'POST', 'PUT', 'PATCH', 'DELETE'}:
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
        required = {
            'organization', 'user', 'customer', 'order', 'reminder', 'setting',
            'facebook_inbox_page', 'facebook_inbox_conversation',
            'facebook_inbox_message', 'crm_notification',
        }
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


def extract_latest_customer_phone(messages, page_id):
    hotline_numbers = configured_hotline_numbers()
    candidates = []
    for message in messages:
        sender_id = str((message.get('from') or {}).get('id') or '')
        if not sender_id or sender_id == str(page_id):
            continue
        message_at = parse_facebook_message_time(
            message.get('created_time') or message.get('timestamp'),
        )
        if not message_at:
            continue
        text_value = message.get('message') or message.get('story') or ''
        for phone in extract_phone_numbers(text_value):
            if phone not in hotline_numbers:
                candidates.append((message_at, phone))
    if not candidates:
        return '', None
    latest_at, phone = max(candidates, key=lambda item: item[0])
    return phone, latest_at


def normalize_location_name(location):
    if not isinstance(location, str):
        return ''
    value = re.sub(r'\s+', ' ', location.strip(' ,:-'))
    aliases = {
        'tp.hcm': 'TP.HCM', 'tp hcm': 'TP.HCM', 'tphcm': 'TP.HCM',
        'sài gòn': 'Hồ Chí Minh', 'hồ chí minh': 'Hồ Chí Minh',
        'thành phố hồ chí minh': 'Hồ Chí Minh', 'ho chi minh city': 'Hồ Chí Minh',
        'tp.hcm': 'Hồ Chí Minh', 'tp hcm': 'Hồ Chí Minh', 'tphcm': 'Hồ Chí Minh',
        'hà nội': 'Hà Nội', 'ha noi': 'Hà Nội',
        'gia viễn': 'Gia Viễn, Ninh Bình', 'gia vien': 'Gia Viễn, Ninh Bình',
        'củ chi': 'Củ Chi, TP.HCM', 'cu chi': 'Củ Chi, TP.HCM',
        'thủ đức': 'Thủ Đức, TP.HCM', 'thu duc': 'Thủ Đức, TP.HCM',
        'biên hòa': 'Biên Hòa, Đồng Nai', 'bien hoa': 'Biên Hòa, Đồng Nai',
        'đồng nai': 'Đồng Nai', 'dong nai': 'Đồng Nai',
        'bình dương': 'Bình Dương', 'binh duong': 'Bình Dương',
        'ninh bình': 'Ninh Bình', 'ninh binh': 'Ninh Bình',
        'ung hòa': 'Ứng Hòa, Hà Nội', 'ung hoa': 'Ứng Hòa, Hà Nội',
    }
    key = value.casefold()
    if key in aliases:
        return aliases[key]
    return value.title().replace('Thành Phố', 'Thành phố')[:200]


def extract_location(text_value):
    if not text_value:
        return ''
    text = re.sub(r'[ \t]+', ' ', text_value).strip()
    location_prefix = re.compile(
        r'(?:địa\s+chỉ\s+(?:là\s+|ở\s+|tại\s+)?|khu\s+vực\s+|'
        r'quê\s+(?:ở|tại)\s+|đang\s+(?:ở|tại)\s+|'
        r'sống\s+(?:ở|tại)\s+|(?:ở|tại)\s+)'
        r'(?P<location>.+?)(?=(?:,\s*|\s+)(?:cần|muốn|sđt|số|điện thoại|liên hệ|gọi|để|'
        r'mình|tôi|em|anh|chị|bạn|chúng\s+tôi)\b|[;\n]|\.(?=\s|$|'
        r'(?:cần|muốn|sđt|số|điện thoại|liên hệ|gọi|để|mình|tôi|em|anh|chị|bạn)\b)|$)',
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
        'bắc ninh', 'ninh bình', 'gia viễn', 'củ chi', 'thủ đức', 'bình dương',
        'đồng nai', 'ứng hòa', 'quận 10', 'quận 11', 'quận 12', 'quận 1', 'quận 2',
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


def get_organization_setting_value(key, organization_id, default=None):
    value = os.environ.get(key)
    if value:
        return value
    setting = Setting.query.filter_by(
        key=key, organization_id=organization_id,
    ).first()
    return setting.value if setting and setting.value else default


HANOI_SALES_ROTATION_SETTING_KEY = 'HANOI_SALES_DAILY_ROTATION'


def hanoi_local_date():
    return datetime.now(timezone(timedelta(hours=7))).date()


def is_hanoi_location(location):
    if not isinstance(location, str):
        return False
    normalized = unicodedata.normalize('NFKD', location or '')
    normalized = ''.join(
        character for character in normalized
        if not unicodedata.combining(character)
    ).casefold()
    normalized = re.sub(r'[^a-z0-9]+', ' ', normalized).strip()
    return bool(
        re.search(r'(?<!\w)ha\s+noi(?!\w)', normalized)
        or re.search(r'(?<!\w)hanoi(?!\w)', normalized)
    )


def parse_hanoi_sales_rotation(setting):
    if not setting or not setting.value:
        return None
    try:
        config = json.loads(setting.value)
        raw_user_ids = config.get('user_ids')
        start_date = date.fromisoformat(config.get('start_date') or '')
    except (AttributeError, TypeError, ValueError, json.JSONDecodeError):
        logger.warning(
            'Invalid Hanoi Sales rotation settings for organization %s.',
            setting.organization_id,
        )
        return None
    if not isinstance(raw_user_ids, list):
        logger.warning(
            'Invalid Hanoi Sales rotation roster for organization %s.',
            setting.organization_id,
        )
        return None
    user_ids = []
    for raw_user_id in raw_user_ids:
        if (
            isinstance(raw_user_id, bool)
            or not isinstance(raw_user_id, int)
            or raw_user_id < 1
            or raw_user_id in user_ids
        ):
            logger.warning(
                'Invalid Hanoi Sales rotation roster for organization %s.',
                setting.organization_id,
            )
            return None
        user_ids.append(raw_user_id)
    return {'user_ids': user_ids, 'start_date': start_date}


def get_hanoi_daily_sales_user_id(organization_id, assignment_date=None):
    setting = Setting.query.filter_by(
        organization_id=organization_id,
        key=HANOI_SALES_ROTATION_SETTING_KEY,
    ).with_for_update().first()
    config = parse_hanoi_sales_rotation(setting)
    if not config or len(config['user_ids']) < 2:
        return None

    assignment_date = assignment_date or hanoi_local_date()
    scheduled = HanoiSalesDailyRotation.query.filter_by(
        organization_id=organization_id,
        rotation_date=assignment_date,
    ).with_for_update().first()
    if scheduled:
        scheduled_user = User.query.filter_by(
            id=scheduled.sales_user_id,
            organization_id=organization_id,
            role='sales',
            is_active=True,
        ).first()
        if scheduled_user:
            return scheduled_user.id

    if assignment_date < config['start_date']:
        return None

    active_users = User.query.filter(
        User.organization_id == organization_id,
        User.role == 'sales',
        User.is_active.is_(True),
        User.id.in_(config['user_ids']),
    ).all()
    active_ids = {user.id for user in active_users}
    ordered_active_ids = [
        user_id for user_id in config['user_ids'] if user_id in active_ids
    ]
    if not ordered_active_ids:
        logger.warning(
            'Hanoi Sales rotation has no active Sales for organization %s.',
            organization_id,
        )
        return None

    days_since_start = (assignment_date - config['start_date']).days
    selected_user_id = ordered_active_ids[days_since_start % len(ordered_active_ids)]
    if scheduled:
        scheduled.sales_user_id = selected_user_id
    else:
        db.session.add(HanoiSalesDailyRotation(
            organization_id=organization_id,
            rotation_date=assignment_date,
            sales_user_id=selected_user_id,
        ))
    db.session.flush()
    return selected_user_id


def facebook_new_customer_assignment(
    organization_id, location, page_id, page_sales_assignments,
):
    if is_hanoi_location(location):
        hanoi_sales_user_id = get_hanoi_daily_sales_user_id(organization_id)
        if hanoi_sales_user_id:
            return hanoi_sales_user_id, None
    page_sales_user_id = page_sales_assignments.get(page_id)
    return (
        page_sales_user_id,
        page_id if page_sales_user_id is not None else None,
    )


ORDER_COMPANY_SETTING_KEYS = {
    'company_name': 'ORDER_COMPANY_NAME',
    'company_bank_account': 'ORDER_COMPANY_BANK_ACCOUNT',
    'company_phone': 'ORDER_COMPANY_PHONE',
    'company_tax_id': 'ORDER_COMPANY_TAX_ID',
}
ORDER_COMPANY_ADDRESSES_SETTING_KEY = 'ORDER_COMPANY_ADDRESSES'
ORDER_COMPANY_LEGACY_ADDRESS_SETTING_KEY = 'ORDER_COMPANY_ADDRESS'


def get_order_company_profile(organization_id):
    from order_pdf import DEFAULT_ORDER_COMPANY_PROFILE

    profile = DEFAULT_ORDER_COMPANY_PROFILE.copy()
    profile['company_addresses'] = [
        address.copy()
        for address in DEFAULT_ORDER_COMPANY_PROFILE['company_addresses']
    ]
    for field, key in ORDER_COMPANY_SETTING_KEYS.items():
        setting = Setting.query.filter_by(
            organization_id=organization_id,
            key=key,
        ).first()
        if setting and setting.value is not None:
            profile[field] = setting.value

    addresses_setting = Setting.query.filter_by(
        organization_id=organization_id,
        key=ORDER_COMPANY_ADDRESSES_SETTING_KEY,
    ).first()
    has_saved_addresses = False
    if addresses_setting and addresses_setting.value:
        try:
            saved_addresses = json.loads(addresses_setting.value)
        except json.JSONDecodeError:
            logger.warning(
                'Invalid order company addresses for organization %s',
                organization_id,
            )
        else:
            if isinstance(saved_addresses, list):
                parsed_addresses = []
                for address in saved_addresses:
                    if not isinstance(address, dict):
                        continue
                    value = address.get('address')
                    if not isinstance(value, str) or not value.strip():
                        continue
                    label = address.get('label')
                    parsed_addresses.append({
                        'label': label.strip() if isinstance(label, str) and label.strip() else 'Địa chỉ',
                        'address': value.strip(),
                    })
                if parsed_addresses:
                    profile['company_addresses'] = parsed_addresses
                    has_saved_addresses = True

    legacy_address = Setting.query.filter_by(
        organization_id=organization_id,
        key=ORDER_COMPANY_LEGACY_ADDRESS_SETTING_KEY,
    ).first()
    if (
        legacy_address
        and legacy_address.value
        and not has_saved_addresses
    ):
        profile['company_addresses'] = [{
            'label': 'Địa chỉ',
            'address': legacy_address.value,
        }]
    return profile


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
    """Fetch profile fields by default; deployments can opt out explicitly."""
    setting = os.environ.get('FACEBOOK_FETCH_PROFILE', 'true').strip().lower()
    return setting in {
        '1', 'true', 'yes', 'on'
    }


def find_active_sync_job(organization_id, sync_type):
    return SyncJob.query.filter_by(
        organization_id=organization_id,
        sync_type=sync_type,
    ).filter(
        SyncJob.status.in_(('queued', 'running')),
    ).first()


def get_facebook_page_sales_assignments(organization_id):
    assignments = db.session.query(
        FacebookInboxPage.page_id, User.id,
    ).join(
        User, FacebookInboxPage.assigned_user_id == User.id,
    ).filter(
        FacebookInboxPage.organization_id == organization_id,
        User.organization_id == organization_id,
        User.role == 'sales',
        User.is_active.is_(True),
    ).all()
    return {str(page_id): user_id for page_id, user_id in assignments}


def assign_customer_to_facebook_page(customer, page_id, assigned_user_id):
    if assigned_user_id is not None:
        customer.assigned_user_id = assigned_user_id
        customer.auto_assigned_page_id = str(page_id)
    elif customer.auto_assigned_page_id:
        customer.assigned_user_id = None
        customer.auto_assigned_page_id = None


def facebook_phone_matches_customer(customer, phone):
    customer_phone, _ = normalize_order_phone(customer.phone)
    incoming_phone, _ = normalize_order_phone(phone)
    return bool(customer_phone and customer_phone == incoming_phone)


def update_customer_facebook_phone_source(
    customer, page_id, page_name, phone, phone_source_at,
    page_sales_assignments,
):
    page_id = str(page_id or '')
    phone_source_at = parse_facebook_message_time(phone_source_at)
    if not page_id or not phone or not phone_source_at:
        return False
    current_source_at = parse_facebook_message_time(customer.phone_source_at)
    same_phone = facebook_phone_matches_customer(customer, phone)
    if same_phone:
        if current_source_at and (
            phone_source_at > current_source_at
            or (
                phone_source_at == current_source_at
                and customer.phone_source_page_id
            )
        ):
            return False
    elif current_source_at and phone_source_at <= current_source_at:
        return False

    if not same_phone:
        customer.phone = phone
    customer.phone_source_page_id = page_id
    customer.phone_source_at = phone_source_at
    customer.page_name = page_name or customer.page_name
    if customer.assigned_user_id is None or customer.auto_assigned_page_id:
        assign_customer_to_facebook_page(
            customer,
            page_id,
            page_sales_assignments.get(page_id),
        )
    return True


def find_facebook_customer_by_phone(organization_id, phone):
    _, phone_variants = normalize_order_phone(phone)
    if not phone_variants:
        return None
    customers = Customer.query.filter(
        Customer.organization_id == organization_id,
        normalized_customer_phone_expression().in_(phone_variants),
    ).order_by(Customer.id).all()
    if not customers:
        return None

    def phone_source_order(customer):
        source_at = parse_facebook_message_time(customer.phone_source_at)
        created_at = parse_facebook_message_time(customer.created_at)
        return (
            source_at is None,
            source_at or datetime.max,
            created_at or datetime.max,
            customer.id,
        )

    return min(customers, key=phone_source_order)


def import_facebook_messages(messages, commit=True, page_sales_assignments=None):
    imported = 0
    updated = 0
    page_sales_assignments = page_sales_assignments or {}
    for item in messages:
        payload = build_customer_from_message(item)
        if not payload['name']:
            continue
        page_id = str(item.get('page_id') or '')
        phone_source_at = parse_facebook_message_time(
            item.get('phone_source_at'),
        )
        page_assigned_user_id = page_sales_assignments.get(page_id)

        customer = None
        matched_by_phone = False
        # Match existing profiles by conversation, Facebook ID, or normalized phone.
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
        if customer is None and payload['phone']:
            customer = find_facebook_customer_by_phone(
                active_organization_id(), payload['phone'],
            )
            matched_by_phone = customer is not None
        if customer is None and not payload.get('facebook_id'):
            # Only dedup by name when no facebook_id — avoid merging distinct FB users
            customer = Customer.query.filter(
                Customer.organization_id == active_organization_id(),
                Customer.name == payload['name'], Customer.source == 'facebook',
            ).first()

        if not payload['phone'] and (customer is None or not customer.phone):
            continue

        if customer is None:
            assigned_user_id, auto_assigned_page_id = (
                facebook_new_customer_assignment(
                    active_organization_id(),
                    payload['location'],
                    page_id,
                    page_sales_assignments,
                )
            )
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
                assigned_user_id=assigned_user_id,
                auto_assigned_page_id=auto_assigned_page_id,
                phone_source_page_id=(
                    page_id if payload['phone'] and phone_source_at else None
                ),
                phone_source_at=(
                    phone_source_at if payload['phone'] and phone_source_at else None
                ),
            )
            db.session.add(customer)
            db.session.flush()
            add_customer_notification(
                customer,
                'customer_created',
                'Có khách hàng mới',
                f'{customer.name} vừa được thêm vào CRM.',
            )
            imported += 1
        else:
            if matched_by_phone or (
                page_id
                and customer.phone_source_page_id
                and customer.phone_source_page_id != page_id
            ):
                if (
                    payload['phone']
                    and phone_source_at
                    and page_id
                    and facebook_phone_matches_customer(customer, payload['phone'])
                ):
                    update_customer_facebook_phone_source(
                        customer,
                        page_id,
                        payload['page_name'],
                        payload['phone'],
                        phone_source_at,
                        page_sales_assignments,
                    )
                incoming_message_at = parse_facebook_message_time(
                    payload['last_message_date'],
                )
                existing_message_at = parse_facebook_message_time(
                    customer.last_message_date,
                )
                if (
                    not existing_message_at
                    or not incoming_message_at
                    or incoming_message_at >= existing_message_at
                ):
                    customer.last_message_date = payload['last_message_date']
                    customer.message_excerpt = (
                        payload['message_excerpt'] or customer.message_excerpt
                    )
                customer.message_count = (
                    (customer.message_count or 0) + payload['message_count']
                )
                updated += 1
                continue

            previous_profile = customer_profile_snapshot(customer)
            customer.name = payload['name'] or customer.name
            customer.first_name = payload['first_name'] or customer.first_name
            customer.last_name = payload['last_name'] or customer.last_name
            customer.facebook_id = payload['facebook_id'] or customer.facebook_id
            customer.conversation_id = payload['conversation_id'] or customer.conversation_id
            customer.profile_pic = payload['profile_pic'] or customer.profile_pic
            customer.gender = payload['gender'] or customer.gender
            customer.locale = payload['locale'] or customer.locale
            if payload['phone'] and phone_source_at and page_id:
                update_customer_facebook_phone_source(
                    customer,
                    page_id,
                    payload['page_name'],
                    payload['phone'],
                    phone_source_at,
                    page_sales_assignments,
                )
            elif item.get('from_facebook_sync'):
                if (
                    not page_id
                    or not customer.phone_source_page_id
                    or customer.phone_source_page_id == page_id
                ) and (
                    not payload['page_name']
                    or not customer.page_name
                    or customer.page_name == payload['page_name']
                ) and not customer.phone_source_at:
                    customer.phone = payload['phone']
                    if not payload['phone']:
                        customer.phone_source_at = None
            elif payload['phone']:
                customer.phone = payload['phone']
            customer.location = payload['location'] or customer.location
            if not customer.page_name and payload['page_name']:
                customer.page_name = payload['page_name']
            if (
                page_id
                and customer.phone_source_page_id is None
                and customer.page_name == payload['page_name']
                and customer.assigned_user_id is None
                and page_assigned_user_id is not None
            ):
                assign_customer_to_facebook_page(
                    customer, page_id, page_assigned_user_id,
                )
            customer.last_message_date = payload['last_message_date']
            customer.message_excerpt = payload['message_excerpt'] or customer.message_excerpt
            customer.notes = payload['notes']
            customer.source = 'facebook'
            customer.message_count = (
                (customer.message_count or 0) + payload['message_count']
            )
            customer.tags = payload['tags'] or customer.tags
            notify_customer_profile_update(customer, previous_profile)
            updated += 1
    if commit:
        db.session.commit()
    return imported, updated


def save_facebook_sync_cursors(cursor_updates, organization_id=None, commit=True):
    if not cursor_updates:
        return
    organization_id = organization_id or active_organization_id()
    page_ids = {item['page_id'] for item in cursor_updates}
    conversation_ids = {item['conversation_id'] for item in cursor_updates}
    existing_cursors = FacebookSyncCursor.query.filter(
        FacebookSyncCursor.organization_id == organization_id,
        FacebookSyncCursor.page_id.in_(page_ids),
        FacebookSyncCursor.conversation_id.in_(conversation_ids),
    ).all()
    by_key = {
        (cursor.page_id, cursor.conversation_id): cursor
        for cursor in existing_cursors
    }

    now = datetime.utcnow()
    for update in cursor_updates:
        key = (update['page_id'], update['conversation_id'])
        cursor = by_key.get(key)
        if cursor is None:
            cursor = FacebookSyncCursor(
                organization_id=organization_id,
                page_id=update['page_id'],
                conversation_id=update['conversation_id'],
            )
            db.session.add(cursor)
            by_key[key] = cursor
        cursor_time = parse_facebook_message_time(cursor.last_message_at)
        update_time = parse_facebook_message_time(update.get('last_message_at'))
        if cursor_time and update_time and update_time < cursor_time:
            continue
        cursor.last_message_id = update.get('last_message_id') or cursor.last_message_id
        cursor.last_message_at = update_time or cursor.last_message_at
        cursor.updated_at = now
    if commit:
        db.session.commit()


def save_facebook_page_sync_states(state_updates, organization_id=None):
    if not state_updates:
        return
    organization_id = organization_id or active_organization_id()
    page_ids = {item['page_id'] for item in state_updates}
    existing_states = FacebookPageSyncState.query.filter(
        FacebookPageSyncState.organization_id == organization_id,
        FacebookPageSyncState.page_id.in_(page_ids),
    ).all()
    by_page_id = {state.page_id: state for state in existing_states}

    now = datetime.utcnow()
    for update in state_updates:
        page_id = update['page_id']
        state = by_page_id.get(page_id)
        if state is None:
            state = FacebookPageSyncState(
                organization_id=organization_id,
                page_id=page_id,
            )
            db.session.add(state)
            by_page_id[page_id] = state
        state.latest_conversation_id = update.get('latest_conversation_id')
        state.updated_at = now
    db.session.commit()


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
        base_url = f'https://graph.facebook.com/{FACEBOOK_GRAPH_API_VERSION}/{endpoint}'
        params = {'access_token': access_token}
        if extra_params:
            params.update({key: str(value) for key, value in extra_params.items() if value is not None})
        url = f'{base_url}?{urlencode(params)}'

    safe_endpoint = endpoint if not endpoint.startswith('http') else urlsplit(endpoint).path
    t0 = time.time()
    req = Request(url, headers={'User-Agent': 'CRM-HAY/1.0'})
    for attempt in range(2):
        try:
            with urlopen(req, timeout=FACEBOOK_API_TIMEOUT) as response:
                payload = json.loads(response.read().decode('utf-8'))
            break
        except HTTPError as exc:
            if exc.code not in {500, 502, 503, 504} or attempt == 1:
                elapsed = time.time() - t0
                logger.error("Facebook API FAIL %s %.2fs: %s", safe_endpoint, elapsed, exc)
                raise
            logger.warning(
                "Facebook API temporary HTTP %d for %s; retrying once.",
                exc.code, safe_endpoint,
            )
            exc.close()
            time.sleep(1)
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


def post_facebook_json(endpoint, access_token, payload):
    url = (
        f'https://graph.facebook.com/{FACEBOOK_GRAPH_API_VERSION}/'
        f'{endpoint}?{urlencode({"access_token": access_token})}'
    )
    req = Request(
        url,
        data=json.dumps(payload).encode('utf-8'),
        headers={'Content-Type': 'application/json', 'User-Agent': 'CRM-HAY/1.0'},
        method='POST',
    )
    try:
        with urlopen(req, timeout=FACEBOOK_API_TIMEOUT) as response:
            result = json.loads(response.read().decode('utf-8'))
    except HTTPError as exc:
        response_body = exc.read().decode('utf-8', errors='replace')
        try:
            error = json.loads(response_body).get('error') or {}
            message = error.get('message') or f'HTTP {exc.code}'
        except (ValueError, AttributeError):
            message = f'HTTP {exc.code}'
        logger.error('Facebook send API failed for %s: %s', endpoint, message)
        raise ValueError(f'Facebook không gửi được tin nhắn: {message}') from exc
    except (URLError, TimeoutError) as exc:
        logger.error('Facebook send API unavailable for %s: %s', endpoint, exc)
        raise ValueError('Không kết nối được Facebook để gửi tin nhắn.') from exc

    if not isinstance(result, dict):
        raise ValueError('Facebook trả về dữ liệu gửi tin nhắn không hợp lệ.')
    if result.get('error'):
        message = (result.get('error') or {}).get('message') or 'Lỗi Graph API'
        raise ValueError(f'Facebook không gửi được tin nhắn: {message}')
    return result


def upload_facebook_message_attachment(page_id, access_token, uploaded_file):
    allowed_types = {
        'image/jpeg', 'image/png', 'image/gif', 'image/webp', 'application/pdf',
    }
    content_type = (uploaded_file.mimetype or '').lower()
    if content_type not in allowed_types:
        raise ValueError('Chỉ hỗ trợ ảnh JPG, PNG, GIF, WebP hoặc tệp PDF.')
    content = uploaded_file.read(7 * 1024 * 1024 + 1)
    if not content:
        raise ValueError('Tệp tải lên đang trống.')
    if len(content) > 7 * 1024 * 1024:
        raise ValueError('Tệp đính kèm vượt quá giới hạn 7 MB.')

    boundary = f'----CRMHay{uuid.uuid4().hex}'
    attachment_type = 'image' if content_type.startswith('image/') else 'file'
    attachment_metadata = json.dumps({
        'attachment': {
            'type': attachment_type,
            'payload': {'is_reusable': True},
        },
    })
    filename = os.path.basename(uploaded_file.filename or 'attachment')
    filename = re.sub(r'[^A-Za-z0-9._-]', '_', filename)[:120] or 'attachment'
    body = b''.join([
        f'--{boundary}\r\nContent-Disposition: form-data; name="message"\r\n'
        'Content-Type: application/json\r\n\r\n'.encode('utf-8'),
        attachment_metadata.encode('utf-8'),
        f'\r\n--{boundary}\r\nContent-Disposition: form-data; name="filedata"; '
        f'filename="{filename}"\r\nContent-Type: {content_type}\r\n\r\n'.encode('utf-8'),
        content,
        f'\r\n--{boundary}--\r\n'.encode('utf-8'),
    ])
    url = (
        f'https://graph.facebook.com/{FACEBOOK_GRAPH_API_VERSION}/'
        f'{page_id}/message_attachments?{urlencode({"access_token": access_token})}'
    )
    req = Request(
        url,
        data=body,
        headers={
            'Content-Type': f'multipart/form-data; boundary={boundary}',
            'User-Agent': 'CRM-HAY/1.0',
        },
        method='POST',
    )
    try:
        with urlopen(req, timeout=FACEBOOK_API_TIMEOUT) as response:
            result = json.loads(response.read().decode('utf-8'))
    except HTTPError as exc:
        response_body = exc.read().decode('utf-8', errors='replace')
        try:
            message = (json.loads(response_body).get('error') or {}).get('message')
        except (ValueError, AttributeError):
            message = None
        logger.error('Facebook attachment upload failed for page %s: %s', page_id, message or exc.code)
        raise ValueError(
            f'Facebook không tải được tệp đính kèm: {message or "lỗi HTTP"}'
        ) from exc
    except (URLError, TimeoutError) as exc:
        logger.error('Facebook attachment upload unavailable for page %s: %s', page_id, exc)
        raise ValueError('Không kết nối được Facebook để tải tệp lên.') from exc
    if not isinstance(result, dict):
        raise ValueError('Facebook trả về dữ liệu tệp đính kèm không hợp lệ.')
    attachment_id = (result or {}).get('attachment_id')
    if not attachment_id:
        raise ValueError('Facebook không trả về mã tệp đính kèm.')
    return attachment_id, attachment_type, filename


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


def get_facebook_inbox_pages():
    token = get_facebook_token()
    if not token:
        raise ValueError('Chưa cấu hình Facebook Page Access Token.')

    account_pages = fetch_all_facebook_pages(token)
    pages = resolve_page_access_tokens(token, account_pages) if account_pages else []
    if not pages:
        pages = resolve_facebook_pages(token)
    if not pages and os.environ.get('FACEBOOK_PAGE_ID'):
        pages = [{
            'id': os.environ['FACEBOOK_PAGE_ID'],
            'name': os.environ.get('FACEBOOK_PAGE_NAME', 'Facebook Page'),
            'access_token': token,
        }]
    if not pages:
        raise ValueError(
            'Không lấy được danh sách Facebook Page. Kiểm tra token và quyền quản lý Page.'
        )
    return pages


def facebook_inbox_attachment_list(message):
    raw_attachments = message.get('attachments') or []
    if isinstance(raw_attachments, dict):
        attachments = raw_attachments.get('data') or []
    else:
        attachments = raw_attachments
    result = []
    for item in attachments:
        if not isinstance(item, dict):
            continue
        payload = item.get('payload') or {}
        if not isinstance(payload, dict):
            payload = {}
        image_data = payload.get('image_data') or {}
        url = payload.get('url') or image_data.get('url')
        result.append({
            'type': (item.get('type') or 'file')[:30],
            'url': url if isinstance(url, str) and url.startswith('https://') else None,
            'name': (item.get('name') or '')[:200],
        })
    return result


def upsert_facebook_inbox_conversation(
    organization_id, page, raw_conversation, mark_unread=False,
    page_sales_assignments=None,
):
    page_sales_assignments = page_sales_assignments or {}
    page_id = str(page.get('id') or '')
    page_name = page.get('name') or 'Facebook Page'
    participants = (raw_conversation.get('participants') or {}).get('data') or []
    participant = next(
        (item for item in participants if str(item.get('id') or '') != page_id),
        {},
    )
    participant_id = str(participant.get('id') or '')
    participant_name = (participant.get('name') or '').strip()
    conversation_id = str(raw_conversation.get('id') or '')
    if not conversation_id and participant_id:
        conversation_id = f'psid:{participant_id}'
    if not page_id or not conversation_id:
        return None

    messages = (raw_conversation.get('messages') or {}).get('data') or []
    customer_message_text = '\n'.join(
        str(message.get('message') or message.get('text') or '')
        for message in messages
        if str((message.get('from') or {}).get('id') or '') != page_id
    )
    customer_location = extract_location(customer_message_text)
    latest_phone, latest_phone_at = extract_latest_customer_phone(
        messages, page_id,
    )
    inbox_conversation = FacebookInboxConversation.query.filter_by(
        organization_id=organization_id,
        page_id=page_id,
        conversation_id=conversation_id,
    ).first()
    if inbox_conversation is None and participant_id:
        inbox_conversation = FacebookInboxConversation.query.filter_by(
            organization_id=organization_id,
            page_id=page_id,
            participant_id=participant_id,
        ).first()
        if inbox_conversation:
            id_collision = FacebookInboxConversation.query.filter_by(
                organization_id=organization_id,
                page_id=page_id,
                conversation_id=conversation_id,
            ).first()
            if not id_collision:
                inbox_conversation.conversation_id = conversation_id
            else:
                inbox_conversation = id_collision

    customer = None
    customer_created = False
    matched_by_phone = False
    if participant_id:
        existing_customer = Customer.query.filter_by(
            organization_id=organization_id,
            facebook_id=participant_id,
        ).first()
        # A Facebook-scoped participant ID (PSID) is a stable identity
        # for this Page conversation. Do not require a phone number to link it.
        if existing_customer:
            customer = existing_customer
    if customer is None and inbox_conversation and inbox_conversation.customer_id:
        existing_customer = Customer.query.filter_by(
            id=inbox_conversation.customer_id,
            organization_id=organization_id,
        ).first()
        if existing_customer:
            customer = existing_customer
    if customer is None and latest_phone:
        customer = find_facebook_customer_by_phone(
            organization_id, latest_phone,
        )
        matched_by_phone = customer is not None
    previous_profile = None
    if customer is None and participant_id and latest_phone:
        assigned_user_id, auto_assigned_page_id = (
            facebook_new_customer_assignment(
                organization_id,
                customer_location,
                page_id,
                page_sales_assignments,
            )
        )
        customer = Customer(
            organization_id=organization_id,
            name=participant_name or 'Khách hàng Facebook',
            facebook_id=participant_id,
            conversation_id=conversation_id,
            phone=latest_phone,
            phone_source_page_id=page_id,
            phone_source_at=latest_phone_at,
            page_name=page_name,
            location=customer_location or None,
            source='facebook',
            assigned_user_id=assigned_user_id,
            auto_assigned_page_id=auto_assigned_page_id,
        )
        db.session.add(customer)
        db.session.flush()
        customer_created = True
        add_customer_notification(
            customer,
            'customer_created',
            'Có khách hàng mới',
            f'{customer.name} vừa được thêm vào CRM.',
        )
    if customer:
        profile_is_linked_from_another_page = (
            matched_by_phone
            or (
                customer.phone_source_page_id
                and customer.phone_source_page_id != page_id
            )
        )
        if not profile_is_linked_from_another_page:
            previous_profile = customer_profile_snapshot(customer)
            if participant_name and (
                not customer.name or customer.name == 'Khách hàng Facebook'
            ):
                customer.name = participant_name
            # Keep one canonical customer identity; each inbox thread retains
            # its own Facebook IDs on FacebookInboxConversation.
            customer.facebook_id = customer.facebook_id or participant_id
            customer.conversation_id = customer.conversation_id or conversation_id
            customer.source = 'facebook'
            if not customer.page_name:
                customer.page_name = page_name
                if (
                    customer.assigned_user_id is None
                    and page_sales_assignments.get(page_id) is not None
                ):
                    assign_customer_to_facebook_page(
                        customer, page_id, page_sales_assignments[page_id],
                    )

    if inbox_conversation is None:
        inbox_conversation = FacebookInboxConversation(
            organization_id=organization_id,
            page_id=page_id,
            page_name=page_name,
            conversation_id=conversation_id,
            participant_id=participant_id or None,
            participant_name=participant_name or (
                customer.name if customer else 'Khách hàng Facebook'
            ),
            customer_id=customer.id if customer else None,
        )
        db.session.add(inbox_conversation)
        db.session.flush()
    else:
        inbox_conversation.page_name = page_name
        inbox_conversation.participant_id = participant_id or inbox_conversation.participant_id
        inbox_conversation.participant_name = participant_name or (
            customer.name if customer else inbox_conversation.participant_name
        )
        inbox_conversation.customer_id = customer.id if customer else None
    if mark_unread:
        inbox_conversation.is_unread = True

    if customer and latest_phone and (
        not profile_is_linked_from_another_page
        or facebook_phone_matches_customer(customer, latest_phone)
    ):
        update_customer_facebook_phone_source(
            customer,
            page_id,
            page_name,
            latest_phone,
            latest_phone_at,
            page_sales_assignments,
        )
    if customer and not customer_created and previous_profile is not None:
        notify_customer_profile_update(customer, previous_profile)
    latest_message = None
    for raw_message in messages:
        message_id = str(raw_message.get('id') or raw_message.get('mid') or '')
        if not message_id:
            continue
        sender = raw_message.get('from') or {}
        sender_id = str(sender.get('id') or '')
        created_at = parse_facebook_message_time(
            raw_message.get('created_time') or raw_message.get('timestamp')
        ) or datetime.utcnow()
        direction = 'outgoing' if sender_id == page_id else 'incoming'
        existing_message = FacebookInboxMessage.query.filter_by(
            organization_id=organization_id,
            page_id=page_id,
            external_message_id=message_id,
        ).first()
        if existing_message is None:
            db.session.add(FacebookInboxMessage(
                organization_id=organization_id,
                page_id=page_id,
                inbox_conversation_id=inbox_conversation.id,
                external_message_id=message_id,
                sender_id=sender_id or None,
                sender_name=(sender.get('name') or '')[:200] or None,
                direction=direction,
                message_text=(raw_message.get('message') or raw_message.get('text') or '')[:10000],
                attachments=json.dumps(
                    facebook_inbox_attachment_list(raw_message), ensure_ascii=False,
                ),
                created_at=created_at,
            ))
        if latest_message is None or created_at > latest_message[0]:
            latest_message = (created_at, raw_message, direction)

    if latest_message:
        latest_at, message, latest_direction = latest_message
        if not inbox_conversation.last_message_at or latest_at >= inbox_conversation.last_message_at:
            inbox_conversation.last_message_at = latest_at
            inbox_conversation.last_message_text = (
                message.get('message') or message.get('text') or
                ('Tệp đính kèm' if facebook_inbox_attachment_list(message) else '')
            )[:1000]
            if latest_direction == 'incoming' and mark_unread:
                inbox_conversation.is_unread = True
            if customer:
                customer.last_message_date = latest_at
                customer.message_excerpt = inbox_conversation.last_message_text
    else:
        updated_at = parse_facebook_message_time(raw_conversation.get('updated_time'))
        if updated_at and (
            not inbox_conversation.last_message_at
            or updated_at > inbox_conversation.last_message_at
        ):
            inbox_conversation.last_message_at = updated_at
    inbox_conversation.updated_at = datetime.utcnow()
    return inbox_conversation


def sync_facebook_inbox(organization_id, requested_page_id=None, progress_callback=None):
    pages = get_facebook_inbox_pages()
    if requested_page_id:
        pages = [page for page in pages if str(page.get('id')) == str(requested_page_id)]
        if not pages:
            raise ValueError('Page không nằm trong danh sách Page được kết nối.')

    imported = 0
    _, conversation_limit = get_facebook_sync_limits()
    api_call_limit = get_facebook_api_call_limit()
    page_api_call_limit = max(1, api_call_limit // max(len(pages), 1))
    page_sales_assignments = get_facebook_page_sales_assignments(organization_id)
    for page in pages:
        page_id = str(page.get('id') or '')
        if not page_id:
            continue
        page_name = page.get('name') or 'Facebook Page'
        page_record = FacebookInboxPage.query.filter_by(
            organization_id=organization_id,
            page_id=page_id,
        ).first()
        if page_record is None:
            page_record = FacebookInboxPage(
                organization_id=organization_id, page_id=page_id, page_name=page_name,
            )
            db.session.add(page_record)
        else:
            page_record.page_name = page_name
            page_record.updated_at = datetime.utcnow()

        next_url = None
        rounds = 0
        page_api_calls = 0
        page_conversations = 0
        while (
            rounds < MAX_CONVERSATION_PAGES
            and page_api_calls < page_api_call_limit
            and page_conversations < conversation_limit
        ):
            rounds += 1
            params = None if next_url else {
                'fields': (
                    'id,participants{id,name},updated_time,'
                    'messages.limit(25){id,from{id,name},message,created_time,attachments}'
                ),
                'limit': '25',
            }
            payload = fetch_facebook_json(
                next_url or f'{page_id}/conversations',
                page.get('access_token') or get_facebook_token(),
                params,
            )
            page_api_calls += 1
            for raw_conversation in payload.get('data') or []:
                if page_conversations >= conversation_limit:
                    break
                page_conversations += 1
                message_payload = raw_conversation.get('messages') or {}
                messages = list(message_payload.get('data') or [])
                message_next_url = (message_payload.get('paging') or {}).get('next')
                conversation_id = str(raw_conversation.get('id') or '')
                saved_conversation = FacebookInboxConversation.query.filter_by(
                    organization_id=organization_id,
                    page_id=page_id,
                    conversation_id=conversation_id,
                ).first()
                participant_id = next((
                    str(participant.get('id') or '')
                    for participant in (
                        (raw_conversation.get('participants') or {}).get('data') or []
                    )
                    if str(participant.get('id') or '') != page_id
                ), '')
                if saved_conversation is None and participant_id:
                    saved_conversation = FacebookInboxConversation.query.filter_by(
                        organization_id=organization_id,
                        page_id=page_id,
                        participant_id=participant_id,
                    ).first()
                history_complete = bool(
                    saved_conversation and saved_conversation.history_synced
                )
                while (
                    message_next_url
                    and not history_complete
                    and page_api_calls < page_api_call_limit
                ):
                    message_page = fetch_facebook_json(
                        message_next_url,
                        page.get('access_token') or get_facebook_token(),
                    )
                    page_api_calls += 1
                    messages.extend(message_page.get('data') or [])
                    message_next_url = (
                        (message_page.get('paging') or {}).get('next')
                    )
                    if progress_callback:
                        progress_callback(
                            pages.index(page) + 1, len(pages), page_conversations,
                        )
                if message_next_url and not history_complete:
                    logger.warning(
                        'Message history limit reached for Page %s conversation %s.',
                        page_id, conversation_id,
                    )
                else:
                    history_complete = True
                raw_conversation['messages'] = {
                    **message_payload,
                    'data': messages,
                }
                saved_conversation = upsert_facebook_inbox_conversation(
                    organization_id, page, raw_conversation,
                    page_sales_assignments=page_sales_assignments,
                )
                if saved_conversation and history_complete:
                    saved_conversation.history_synced = True
                if saved_conversation:
                    imported += 1
                if progress_callback and (
                    page_conversations % 25 == 0
                    or page_conversations == 1
                ):
                    progress_callback(
                        pages.index(page) + 1, len(pages), page_conversations,
                    )
            next_url = (payload.get('paging') or {}).get('next')
            if not next_url or page_api_calls >= page_api_call_limit:
                break
        if next_url and page_api_calls >= page_api_call_limit:
            logger.warning(
                'Conversation history limit reached for Facebook Page %s.',
                page_id,
            )
        if progress_callback:
            progress_callback(pages.index(page) + 1, len(pages), page_conversations)

    db.session.commit()
    return imported, [
        {'id': str(page.get('id')), 'name': page.get('name') or 'Facebook Page'}
        for page in pages if page.get('id')
    ]


def parse_facebook_message_time(value):
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, (int, float)):
        timestamp = value / 1000 if value > 100000000000 else value
        try:
            parsed = datetime.fromtimestamp(timestamp, timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    elif value:
        try:
            parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
        except (AttributeError, TypeError, ValueError):
            try:
                parsed = datetime.strptime(value, '%Y-%m-%d %H:%M:%S')
            except (TypeError, ValueError):
                return None
    else:
        return None

    if parsed.tzinfo:
        return parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return parsed


def new_messages_after_cursor(messages, last_message_id=None, last_message_at=None):
    new_messages = []
    for message in messages:
        message_id = message.get('id')
        if last_message_id and message_id == last_message_id:
            return new_messages, True
        message_at = parse_facebook_message_time(message.get('created_time'))
        if last_message_at and message_at and message_at < last_message_at:
            return new_messages, True
        new_messages.append(message)
    return new_messages, False


def fetch_managed_facebook_messages(
    max_pages=None, max_conversations_per_page=None, progress_callback=None,
    checkpoint_updates=None, organization_id=None, sync_warnings=None,
    page_checkpoint_updates=None, conversation_callback=None,
    page_checkpoint_callback=None,
):
    token = get_facebook_token()
    if not token:
        return []

    if organization_id is None:
        if has_app_context():
            organization_id = active_organization_id()
        else:
            with app.app_context():
                organization_id = default_organization_id()

    with app.app_context():
        cursors = {
            (cursor.page_id, cursor.conversation_id): (
                cursor.last_message_id, cursor.last_message_at,
            )
            for cursor in FacebookSyncCursor.query.filter_by(
                organization_id=organization_id,
            ).all()
        }
        legacy_customer_dates = dict(
            db.session.query(
                Customer.conversation_id,
                func.max(Customer.last_message_date),
            ).filter(
                Customer.organization_id == organization_id,
                Customer.source == 'facebook',
                Customer.conversation_id.isnot(None),
                Customer.last_message_date.isnot(None),
            ).group_by(Customer.conversation_id).all()
        )
        page_sync_states = {
            state.page_id: state.latest_conversation_id
            for state in FacebookPageSyncState.query.filter_by(
                organization_id=organization_id,
            ).all()
        }

    cursor_updates = []
    page_state_updates = []

    def stage_cursor_update(update):
        if conversation_callback is None or checkpoint_updates is not None:
            cursor_updates.append(update)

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
        total_collected = 0
        api_call_count = 0
        api_call_limit = get_facebook_api_call_limit()
        t_sync_start = time.time()
        total_scanned = 0

        pages_to_sync = page_data if page_limit is None else page_data[:page_limit]
        if progress_callback:
            progress_callback(0, len(pages_to_sync), 0, '')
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
            saved_boundary_id = page_sync_states.get(page_id)
            first_conversation_id = None
            page_list_exhausted = False
            page_messages_complete = True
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
                    'fields': 'participants{id,name},messages.limit(100){id,from{id,name},message,created_time}',
                    'limit': str(CONVERSATIONS_PER_REQUEST),
                }
                try:
                    payload = fetch_facebook_json(next_url or endpoint, page_token, params)
                except HTTPError as exc:
                    if exc.code < 500 or exc.code >= 600:
                        raise
                    warning = f'{page_name} (HTTP {exc.code})'
                    if sync_warnings is not None:
                        sync_warnings.append(warning)
                    logger.exception(
                        'Skipping Page %s after Facebook HTTP %d.',
                        page_name, exc.code,
                    )
                    break
                api_call_count += 1
                conversations = payload.get('data', [])
                paging = payload.get('paging') or {}
                next_page = paging.get('next')
                if not conversations:
                    if next_page:
                        next_url = next_page
                        continue
                    page_list_exhausted = True
                    break

                boundary_index = next((
                    index for index, conversation in enumerate(conversations)
                    if saved_boundary_id
                    and conversation.get('id') == saved_boundary_id
                ), None)
                # Graph returns conversations with recent activity first. Keep
                # that head item as the next run's incremental watermark.
                available_slots = conversation_limit - scanned_for_page
                boundary_in_batch = (
                    boundary_index is not None
                    and boundary_index < available_slots
                )
                if boundary_in_batch:
                    conversations = conversations[:boundary_index + 1]

                if API_RATE_DELAY:
                    time.sleep(API_RATE_DELAY)

                hit_conversation_limit = False
                for conversation in conversations:
                    if scanned_for_page >= conversation_limit:
                        hit_conversation_limit = True
                        break
                    scanned_for_page += 1
                    total_scanned += 1
                    conversation_id = conversation.get('id') or ''
                    if conversation_id and first_conversation_id is None:
                        first_conversation_id = conversation_id
                    participants = conversation.get('participants', {}).get('data', [])
                    messages_payload = conversation.get('messages', {})
                    messages = []
                    latest_message = None
                    cursor_key = (page_id, conversation_id)
                    cursor_state = cursors.get(cursor_key)
                    last_message_id = cursor_state[0] if cursor_state else None
                    last_message_at = (
                        parse_facebook_message_time(cursor_state[1]) if cursor_state
                        else parse_facebook_message_time(
                            legacy_customer_dates.get(conversation.get('id') or ''),
                        )
                    )

                    message_batch = list(messages_payload.get('data', []))
                    if message_batch:
                        latest_message = message_batch[0]
                    new_batch, cursor_found = new_messages_after_cursor(
                        message_batch, last_message_id, last_message_at,
                    )
                    messages.extend(new_batch)
                    message_next_url = (messages_payload.get('paging') or {}).get('next')
                    while message_next_url and not cursor_found and api_call_count < api_call_limit:
                        message_payload = fetch_facebook_json(message_next_url, page_token)
                        api_call_count += 1
                        message_batch = list(message_payload.get('data', []))
                        if latest_message is None and message_batch:
                            latest_message = message_batch[0]
                        new_batch, cursor_found = new_messages_after_cursor(
                            message_batch, last_message_id, last_message_at,
                        )
                        messages.extend(new_batch)
                        message_next_url = (message_payload.get('paging') or {}).get('next')
                    if message_next_url and not cursor_found:
                        page_messages_complete = False
                        continue
                    cursor_update = None
                    if latest_message and conversation.get('id'):
                        latest_message_at = parse_facebook_message_time(
                            latest_message.get('created_time'),
                        )
                        if last_message_at and latest_message_at and latest_message_at < last_message_at:
                            cursor_update = {
                                'page_id': page_id,
                                'conversation_id': conversation['id'],
                                'last_message_id': last_message_id,
                                'last_message_at': last_message_at,
                            }
                        else:
                            cursor_update = {
                                'page_id': page_id,
                                'conversation_id': conversation['id'],
                                'last_message_id': latest_message.get('id') or last_message_id,
                                'last_message_at': latest_message_at or last_message_at,
                            }
                            cursors[cursor_key] = (
                                latest_message.get('id') or last_message_id,
                                latest_message_at or last_message_at,
                            )
                        stage_cursor_update(cursor_update)

                    if progress_callback and (
                        total_scanned % 10 == 0
                        or scanned_for_page == conversation_limit
                    ):
                        progress_callback(
                            page_index + 1, len(pages_to_sync), total_scanned, page_name,
                        )
                    if not messages:
                        if conversation_callback:
                            conversation_callback(None, cursor_update)
                        continue
                    customer_messages = [
                        msg for msg in messages
                        if (msg.get('from') or {}).get('id') and (msg.get('from') or {}).get('id') != page_id
                    ]
                    if not customer_messages:
                        if conversation_callback:
                            conversation_callback(None, cursor_update)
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

                    phone, phone_source_at = extract_latest_customer_phone(
                        messages, page_id,
                    )
                    phone_numbers = extract_customer_phone_numbers(messages, page_id)
                    # Keep phone-less existing conversations in the rescan result
                    # so stale hotline/admin numbers can be cleared.
                    if not phone:
                        phone = phone_numbers[0] if phone_numbers else ''

                    # Prefer a precise address explicitly stated in the chat.
                    location = extract_location(combined_text) or ''
                    message_text = latest_customer_message.get('message') or latest_customer_message.get('story') or '[Hình ảnh/sticker]'

                    # The conversation payload already contains the sender name.
                    # Profile lookup is enabled only where the connected app
                    # has been granted customer profile access.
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
                        except HTTPError as exc:
                            logger.warning(
                                'Facebook customer profile lookup failed with HTTP %s; '
                                'continuing without profile location.',
                                exc.code,
                            )
                        except (URLError, ValueError, KeyError) as exc:
                            logger.warning(
                                'Facebook customer profile lookup failed (%s); '
                                'continuing without profile location.',
                                type(exc).__name__,
                            )
                    if not location and profile_location:
                        location = normalize_location_name(profile_location)

                    message_count = len(messages)

                    customer_record = {
                        'name': customer_name,
                        'first_name': first_name,
                        'last_name': last_name,
                        'facebook_id': customer_id,
                        'conversation_id': conversation_id,
                        'page_id': str(page_id),
                        'phone_source_at': phone_source_at,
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
                    }
                    collected_for_page += 1
                    total_collected += 1
                    if conversation_callback:
                        conversation_callback(customer_record, cursor_update)
                    else:
                        facebook_messages.append(customer_record)

                if boundary_in_batch:
                    page_list_exhausted = True
                    break
                if scanned_for_page >= conversation_limit:
                    if not hit_conversation_limit and not next_page:
                        page_list_exhausted = True
                    break
                if not next_page:
                    page_list_exhausted = True
                    break
                next_url = next_page

            if page_list_exhausted and page_messages_complete:
                page_state_update = {
                    'page_id': page_id,
                    'latest_conversation_id': first_conversation_id,
                }
                if page_checkpoint_callback is None or page_checkpoint_updates is not None:
                    page_state_updates.append(page_state_update)
                if page_checkpoint_callback:
                    page_checkpoint_callback(page_state_update)
                page_sync_states[page_id] = first_conversation_id

            logger.info(
                "END sync page %s mode=%s scanned=%d collected=%d in %.2fs api_calls=%d",
                page_name, 'incremental' if saved_boundary_id else 'initial',
                scanned_for_page, collected_for_page, time.time() - t_page_start,
                api_call_count,
            )
            if progress_callback:
                progress_callback(
                    page_index + 1, len(pages_to_sync), total_scanned, page_name,
                )

            if api_call_count >= api_call_limit:
                break

        logger.info("END Facebook sync total=%d api_calls=%d time=%.2fs",
                     total_collected, api_call_count, time.time() - t_sync_start)
        if checkpoint_updates is not None:
            checkpoint_updates.extend(cursor_updates)
        if page_checkpoint_updates is not None:
            page_checkpoint_updates.extend(page_state_updates)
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


def recover_interrupted_facebook_syncs():
    if celery is not None:
        return

    interrupted_jobs = SyncJob.query.filter(
        SyncJob.status.in_(('queued', 'running')),
    ).all()
    if not interrupted_jobs:
        return

    finished_at = datetime.utcnow()
    for job in interrupted_jobs:
        job.status = 'error'
        job.message = 'Tác vụ bị gián đoạn khi máy chủ khởi động lại. Vui lòng chạy lại đồng bộ Facebook.'
        job.progress_message = job.message[:300]
        job.finished_at = finished_at
    db.session.commit()
    logger.warning('Marked %d interrupted Facebook sync job(s) as failed.', len(interrupted_jobs))


def init_db():
    with app.app_context():
        db.create_all()
        ensure_facebook_page_sync_state_columns()
        ensure_facebook_inbox_page_assignment_columns()
        ensure_facebook_inbox_conversation_history_column()
        ensure_organization_columns()
        ensure_user_columns()
        ensure_customer_columns()
        ensure_sync_job_columns()
        ensure_creative_agent_job_columns()
        ensure_marketing_automation_columns()
        ensure_order_columns()
        ensure_order_payment_columns()
        ensure_reminder_columns()
        ensure_sales_group_columns()
        ensure_sales_product_cost_schema()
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
        if os.environ.get('CRM_SKIP_SYNC_RECOVERY') != '1':
            recover_interrupted_facebook_syncs()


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
    customer_created = customer is None
    if customer_created:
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
        add_customer_notification(
            customer,
            'customer_created',
            'Có khách hàng mới',
            f'{customer.name} vừa được thêm vào CRM.',
        )

    previous_profile = customer_profile_snapshot(customer)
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
    if not customer_created:
        notify_customer_profile_update(customer, previous_profile)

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


def _dashboard_customer_daily_change(today_count, yesterday_count):
    delta = today_count - yesterday_count
    if not delta:
        return 'Không đổi so với hôm qua', 'text-secondary'

    direction = 'Tăng' if delta > 0 else 'Giảm'
    change = f'{direction} {abs(delta):,} khách mới'
    if yesterday_count:
        percentage = round(abs(delta) * 100 / yesterday_count)
        change += f' ({percentage}%)'
    return (
        f'{change} so với hôm qua',
        'text-success' if delta > 0 else 'text-danger',
    )


VIETNAM_UTC_OFFSET = timedelta(hours=7)


def _dashboard_local_date(utc_now=None):
    return ((utc_now or datetime.utcnow()) + VIETNAM_UTC_OFFSET).date()


def _dashboard_utc_start_for_local_date(local_date):
    return datetime.combine(local_date, datetime.min.time()) - VIETNAM_UTC_OFFSET


def _dashboard_customer_trend(customer_query, period, today):
    if period == 'day':
        first_bucket = today - timedelta(days=13)
        previous_bucket = first_bucket - timedelta(days=1)
        current_bucket = first_bucket
    elif period == 'week':
        current_week = today - timedelta(days=today.weekday())
        first_bucket = current_week - timedelta(weeks=11)
        previous_bucket = first_bucket - timedelta(weeks=1)
        current_bucket = first_bucket
    elif period == 'month':
        current_month = today.year * 12 + today.month - 1
        first_month = current_month - 11
        first_bucket = datetime(first_month // 12, first_month % 12 + 1, 1).date()
        previous_month = first_month - 1
        previous_bucket = datetime(
            previous_month // 12, previous_month % 12 + 1, 1,
        ).date()
        current_bucket = first_bucket
    else:
        raise ValueError(f'Unsupported dashboard customer trend period: {period}')

    buckets = []
    while current_bucket <= today:
        buckets.append(current_bucket)
        if period == 'day':
            current_bucket += timedelta(days=1)
        elif period == 'week':
            current_bucket += timedelta(weeks=1)
        else:
            next_month = current_bucket.year * 12 + current_bucket.month
            current_bucket = datetime(
                next_month // 12, next_month % 12 + 1, 1,
            ).date()

    dialect = db.engine.dialect.name
    if dialect == 'postgresql':
        local_created_at = Customer.created_at + text("INTERVAL '7 hours'")
        bucket_expression = func.date_trunc(period, local_created_at)
    elif dialect == 'sqlite':
        local_created_at = func.datetime(Customer.created_at, '+7 hours')
        if period == 'week':
            weekday_offset = (
                cast(func.strftime('%w', local_created_at), Integer) + 6
            ) % 7
            week_modifier = literal('-').concat(
                cast(weekday_offset, String),
            ).concat(literal(' days'))
            bucket_expression = func.date(local_created_at, week_modifier)
        else:
            bucket_format = '%Y-%m-%d' if period == 'day' else '%Y-%m'
            bucket_expression = func.strftime(bucket_format, local_created_at)
    else:
        raise RuntimeError(
            f'Dashboard customer trends are not supported on {dialect}.'
        )

    start_datetime = _dashboard_utc_start_for_local_date(previous_bucket)
    end_datetime = _dashboard_utc_start_for_local_date(
        today + timedelta(days=1),
    )
    grouped_counts = customer_query.with_entities(
        bucket_expression, func.count(Customer.id),
    ).filter(
        Customer.created_at >= start_datetime,
        Customer.created_at < end_datetime,
    ).group_by(bucket_expression).all()
    bucket_formats = {
        'day': '%Y-%m-%d',
        'week': '%Y-%m-%d',
        'month': '%Y-%m',
    }
    counts = {}
    for bucket_value, count in grouped_counts:
        bucket_date = (
            bucket_value.date()
            if isinstance(bucket_value, datetime)
            else datetime.strptime(bucket_value, bucket_formats[period]).date()
        )
        counts[bucket_date] = count

    label_formats = {
        'day': '%d/%m/%Y',
        'week': 'Tuần từ %d/%m/%Y',
        'month': '%m/%Y',
    }
    chart_label_formats = {
        'day': '%d/%m',
        'week': '%d/%m',
        'month': '%m/%y',
    }
    max_count = max((counts.get(bucket, 0) for bucket in buckets), default=0)
    previous_count = counts.get(previous_bucket, 0)
    trend_buckets = []
    for bucket in buckets:
        count = counts.get(bucket, 0)
        delta = count - previous_count
        if delta > 0:
            delta_label = f'+{delta:,}'
            delta_description = f'Tăng {delta:,} khách mới so với kỳ liền trước'
            delta_class = 'text-success'
        elif delta < 0:
            delta_label = f'{delta:,}'
            delta_description = f'Giảm {abs(delta):,} khách mới so với kỳ liền trước'
            delta_class = 'text-danger'
        else:
            delta_label = '0'
            delta_description = 'Không đổi so với kỳ liền trước'
            delta_class = 'text-secondary'
        trend_buckets.append({
            'label': bucket.strftime(label_formats[period]),
            'chart_label': bucket.strftime(chart_label_formats[period]),
            'count': count,
            'bar_height': round(count / max_count * 100, 1) if max_count else 0,
            'delta_label': delta_label,
            'delta_description': delta_description,
            'delta_class': delta_class,
        })
        previous_count = count
    return trend_buckets


@app.route('/')
def index():
    if not current_user():
        return render_template('landing.html')

    now = datetime.utcnow()
    dashboard_today = _dashboard_local_date(now)
    customer_trend_period = request.args.get('customer_period', 'day')
    trend_period_options = {
        'day': 'Ngày',
        'week': 'Tuần',
        'month': 'Tháng',
    }
    if customer_trend_period not in trend_period_options:
        flash('Khoảng thống kê khách hàng không hợp lệ.', 'danger')
        customer_trend_period = 'day'

    month_start = datetime(now.year, now.month, 1)
    today_start = _dashboard_utc_start_for_local_date(dashboard_today)
    tomorrow_start = _dashboard_utc_start_for_local_date(
        dashboard_today + timedelta(days=1),
    )
    yesterday_start = _dashboard_utc_start_for_local_date(
        dashboard_today - timedelta(days=1),
    )
    customer_query = visible_customer_query()
    today_customer_count = customer_query.filter(
        Customer.created_at >= today_start,
        Customer.created_at < tomorrow_start,
    ).count()
    yesterday_customer_count = customer_query.filter(
        Customer.created_at >= yesterday_start,
        Customer.created_at < today_start,
    ).count()
    daily_customer_change, daily_customer_change_class = (
        _dashboard_customer_daily_change(
            today_customer_count, yesterday_customer_count,
        )
    )
    customer_trend_buckets = _dashboard_customer_trend(
        customer_query, customer_trend_period, dashboard_today,
    )
    order_query = Order.query.join(Customer).filter(
        Order.organization_id == active_organization_id(),
        Customer.id.in_(customer_query.with_entities(Customer.id)),
    )
    customer_count = customer_query.count()
    phone_count = customer_query.filter(Customer.phone.isnot(None), Customer.phone != '').count()
    order_count = order_query.count()
    month_order_count = order_query.filter(Order.created_at >= month_start).count()
    revenue = order_query.with_entities(func.coalesce(func.sum(Order.total_amount), 0)).scalar() or 0
    month_revenue = order_query.with_entities(func.coalesce(func.sum(Order.total_amount), 0)).filter(
        Order.created_at >= month_start,
    ).scalar() or 0
    status_summary = order_query.with_entities(
        Order.status,
        func.count(Order.id).label('total'),
        func.coalesce(func.sum(Order.total_amount), 0).label('amount'),
    ).group_by(Order.status).order_by(func.count(Order.id).desc()).all()
    source_summary = customer_query.with_entities(
        Customer.source, func.count(Customer.id).label('total'),
    ).group_by(Customer.source).order_by(func.count(Customer.id).desc()).all()
    recent_customers = customer_query.order_by(Customer.created_at.desc()).limit(10).all()
    reminder_count = 0
    pending_reminders = []
    if 'reminder' in inspect(db.engine).get_table_names():
        reminder_query = visible_reminder_query().filter(Reminder.status == 'pending')
        reminder_count = reminder_query.count()
        pending_reminders = reminder_query.order_by(
            Reminder.due_at.is_(None),
            Reminder.due_at.asc(),
            Reminder.created_at.desc(),
        ).all()
    return render_template(
        'dashboard.html', customer_count=customer_count, phone_count=phone_count,
        today_customer_count=today_customer_count,
        daily_customer_change=daily_customer_change,
        daily_customer_change_class=daily_customer_change_class,
        customer_trend_period=customer_trend_period,
        trend_period_options=trend_period_options,
        customer_trend_buckets=customer_trend_buckets,
        order_count=order_count, month_order_count=month_order_count,
        revenue=revenue, month_revenue=month_revenue,
        status_summary=status_summary, source_summary=source_summary,
        recent_customers=recent_customers,
        reminder_count=reminder_count, pending_reminders=pending_reminders,
    )


@app.route('/reports/customers')
@login_required
def customer_statistics():
    period = request.args.get('period', 'day')
    period_options = {
        'day': 'Ngày',
        'week': 'Tuần',
        'month': 'Tháng',
        'year': 'Năm',
    }
    if period not in period_options:
        flash('Khoảng thống kê không hợp lệ.', 'danger')
        return redirect(url_for('customer_statistics', period='day'))

    today = datetime.utcnow().date()
    start_value = (request.args.get('start') or '').strip()
    end_value = (request.args.get('end') or '').strip()
    if bool(start_value) != bool(end_value):
        flash('Vui lòng chọn cả ngày bắt đầu và ngày kết thúc.', 'danger')
        return redirect(url_for('customer_statistics', period=period))

    if start_value:
        try:
            start_date = datetime.strptime(start_value, '%Y-%m-%d').date()
            end_date = datetime.strptime(end_value, '%Y-%m-%d').date()
        except ValueError:
            flash('Mốc thời gian không hợp lệ.', 'danger')
            return redirect(url_for('customer_statistics', period=period))
        if start_date.strftime('%Y-%m-%d') != start_value or end_date.strftime('%Y-%m-%d') != end_value:
            flash('Mốc thời gian không hợp lệ.', 'danger')
            return redirect(url_for('customer_statistics', period=period))
        if end_date < start_date:
            flash('Ngày kết thúc phải sau hoặc bằng ngày bắt đầu.', 'danger')
            return redirect(url_for('customer_statistics', period=period))
        if end_date > today:
            flash('Ngày kết thúc không thể sau hôm nay.', 'danger')
            return redirect(url_for('customer_statistics', period=period))
    else:
        if period == 'day':
            start_date = today - timedelta(days=29)
        elif period == 'week':
            current_week_start = today - timedelta(days=today.weekday())
            start_date = current_week_start - timedelta(weeks=11)
        elif period == 'month':
            current_month = today.year * 12 + today.month - 1 - 11
            start_date = datetime(current_month // 12, current_month % 12 + 1, 1).date()
        else:
            start_date = datetime(today.year - 4, 1, 1).date()
        end_date = today
        start_value = start_date.strftime('%Y-%m-%d')
        end_value = end_date.strftime('%Y-%m-%d')

    interval_label = (
        f'{start_date.strftime("%d/%m/%Y")} - {end_date.strftime("%d/%m/%Y")}'
    )
    if period == 'day':
        first_bucket = start_date
        last_bucket = end_date
    elif period == 'week':
        first_bucket = start_date - timedelta(days=start_date.weekday())
        last_bucket = end_date - timedelta(days=end_date.weekday())
    elif period == 'month':
        first_bucket = datetime(start_date.year, start_date.month, 1).date()
        last_bucket = datetime(end_date.year, end_date.month, 1).date()
    else:
        first_bucket = datetime(start_date.year, 1, 1).date()
        last_bucket = datetime(end_date.year, 1, 1).date()

    bucket_starts = []
    bucket_start = first_bucket
    while bucket_start <= last_bucket:
        bucket_starts.append(bucket_start)
        if len(bucket_starts) > 1200:
            flash(
                'Khoảng thời gian quá rộng cho mốc thống kê đã chọn. '
                'Hãy thu hẹp khoảng ngày hoặc chọn mốc dài hơn.',
                'danger',
            )
            return redirect(url_for('customer_statistics', period=period))
        if period == 'day':
            bucket_start += timedelta(days=1)
        elif period == 'week':
            bucket_start += timedelta(weeks=1)
        elif period == 'month':
            next_month = bucket_start.year * 12 + bucket_start.month
            bucket_start = datetime(
                next_month // 12,
                next_month % 12 + 1,
                1,
            ).date()
        else:
            bucket_start = datetime(bucket_start.year + 1, 1, 1).date()

    start_datetime = datetime.combine(start_date, datetime.min.time())
    end_datetime = datetime.combine(end_date + timedelta(days=1), datetime.min.time())
    dialect = db.engine.dialect.name
    if dialect == 'postgresql':
        bucket_expression = func.date_trunc(period, Customer.created_at)
    elif dialect == 'sqlite':
        if period == 'week':
            weekday_offset = (
                cast(func.strftime('%w', Customer.created_at), Integer) + 6
            ) % 7
            week_modifier = literal('-').concat(
                cast(weekday_offset, String),
            ).concat(literal(' days'))
            bucket_expression = func.date(Customer.created_at, week_modifier)
        else:
            bucket_format = {
                'day': '%Y-%m-%d',
                'month': '%Y-%m',
                'year': '%Y',
            }[period]
            bucket_expression = func.strftime(bucket_format, Customer.created_at)
    else:
        raise RuntimeError(
            f'Customer statistics are not supported on {dialect}.'
        )

    grouped_counts = visible_customer_query().with_entities(
        bucket_expression,
        func.count(Customer.id),
    ).filter(
        Customer.created_at >= start_datetime,
        Customer.created_at < end_datetime,
    ).group_by(bucket_expression).all()
    bucket_counts = {bucket_start: 0 for bucket_start in bucket_starts}
    bucket_formats = {
        'day': '%Y-%m-%d',
        'week': '%Y-%m-%d',
        'month': '%Y-%m',
        'year': '%Y',
    }
    for bucket_value, count in grouped_counts:
        bucket_date = (
            bucket_value.date()
            if isinstance(bucket_value, datetime)
            else datetime.strptime(bucket_value, bucket_formats[period]).date()
        )
        if bucket_date in bucket_counts:
            bucket_counts[bucket_date] = count

    bucket_label_formats = {
        'day': '%d/%m/%Y',
        'week': 'Tuần từ %d/%m/%Y',
        'month': '%m/%Y',
        'year': '%Y',
    }
    max_bucket_count = max(bucket_counts.values(), default=0)
    buckets = [
        {
            'date': bucket_start,
            'label': bucket_start.strftime(bucket_label_formats[period]),
            'chart_label': bucket_start.strftime(
                '%d/%m' if period in {'day', 'week'}
                else '%m/%y' if period == 'month'
                else '%Y'
            ),
            'count': count,
            'bar_height': round(count / max_bucket_count * 100, 1) if max_bucket_count else 0,
        }
        for bucket_start, count in reversed(list(bucket_counts.items()))
    ]
    return render_template(
        'customer_statistics.html',
        customer_count=visible_customer_query().count(),
        period=period,
        period_label=period_options[period],
        period_options=period_options,
        interval_label=interval_label,
        start_value=start_value,
        end_value=end_value,
        period_customer_count=sum(bucket_counts.values()),
        buckets=buckets,
    )


@app.route('/reports/customers/phones')
@login_required
def customer_phone_statistics():
    phone_query = visible_customer_query().filter(
        Customer.phone.isnot(None),
        Customer.phone != '',
    )
    page_key = func.coalesce(func.nullif(func.trim(Customer.page_name), ''), '')
    page_rows = phone_query.with_entities(
        page_key,
        func.count(Customer.id),
    ).group_by(page_key).order_by(
        func.count(Customer.id).desc(),
        page_key.asc(),
    ).all()
    max_page_count = max((row[1] for row in page_rows), default=0)
    page_statistics = [
        {
            'value': value or '',
            'label': value or 'Chưa gắn Page',
            'count': count,
            'bar_height': round(count / max_page_count * 100, 1) if max_page_count else 0,
        }
        for value, count in page_rows
    ]

    sales_rows = phone_query.with_entities(
        Customer.assigned_user_id,
        func.count(Customer.id),
    ).group_by(Customer.assigned_user_id).order_by(
        func.count(Customer.id).desc(),
        Customer.assigned_user_id.asc(),
    ).all()
    sales_ids = [user_id for user_id, _ in sales_rows if user_id is not None]
    sales_user_names = dict(
        visible_user_query().filter(User.id.in_(sales_ids)).with_entities(
            User.id, User.username,
        ).all()
    ) if sales_ids else {}
    max_sales_count = max((row[1] for row in sales_rows), default=0)
    sales_statistics = [
        {
            'value': str(user_id) if user_id is not None else '',
            'label': (
                sales_user_names.get(user_id, 'Tài khoản không khả dụng')
                if user_id is not None else 'Chưa phân công'
            ),
            'count': count,
            'bar_height': round(count / max_sales_count * 100, 1) if max_sales_count else 0,
        }
        for user_id, count in sales_rows
    ]

    page_selected = 'page_name' in request.args
    sales_selected = 'sales_user_id' in request.args
    if page_selected and sales_selected:
        flash('Vui lòng chọn Page hoặc Sales để xem chi tiết.', 'danger')
        return redirect(url_for('customer_phone_statistics'))

    selected_dimension = None
    selected_filter_value = None
    selected_group_label = None
    detail_query = None
    if page_selected:
        selected_dimension = 'page'
        selected_filter_value = request.args.get('page_name', '')
        selected_group_label = selected_filter_value or 'Chưa gắn Page'
        detail_query = phone_query.filter(page_key == selected_filter_value)
    elif sales_selected:
        selected_dimension = 'sales'
        selected_filter_value = request.args.get('sales_user_id', '')
        if selected_filter_value:
            try:
                sales_user_id = int(selected_filter_value)
            except ValueError:
                flash('Tài khoản Sales không hợp lệ.', 'danger')
                return redirect(url_for('customer_phone_statistics'))
            if sales_user_id < 1:
                flash('Tài khoản Sales không hợp lệ.', 'danger')
                return redirect(url_for('customer_phone_statistics'))
            detail_query = phone_query.filter(Customer.assigned_user_id == sales_user_id)
            selected_group_label = sales_user_names.get(
                sales_user_id,
                'Tài khoản không khả dụng',
            )
        else:
            detail_query = phone_query.filter(Customer.assigned_user_id.is_(None))
            selected_group_label = 'Chưa phân công'

    customer_pagination = None
    previous_page_url = None
    next_page_url = None
    if detail_query is not None:
        customers_page = max(request.args.get('customers_page', 1, type=int), 1)
        customer_pagination = detail_query.options(
            selectinload(Customer.assigned_user),
        ).order_by(
            Customer.created_at.desc(),
            Customer.id.desc(),
        ).paginate(page=customers_page, per_page=50, error_out=False)
        page_args = {}
        if selected_dimension == 'page':
            page_args['page_name'] = selected_filter_value
        else:
            page_args['sales_user_id'] = selected_filter_value
        if customer_pagination.has_prev:
            page_args['customers_page'] = customer_pagination.prev_num
            previous_page_url = url_for('customer_phone_statistics', **page_args)
        if customer_pagination.has_next:
            page_args['customers_page'] = customer_pagination.next_num
            next_page_url = url_for('customer_phone_statistics', **page_args)

    return render_template(
        'customer_phone_statistics.html',
        phone_customer_count=phone_query.count(),
        page_statistics=page_statistics,
        sales_statistics=sales_statistics,
        selected_dimension=selected_dimension,
        selected_filter_value=selected_filter_value,
        selected_group_label=selected_group_label,
        customer_pagination=customer_pagination,
        previous_page_url=previous_page_url,
        next_page_url=next_page_url,
    )


@app.route('/reports/customers/locations')
@login_required
def customer_location_statistics():
    today = datetime.utcnow().date()
    start_value = (request.args.get('start') or '').strip()
    end_value = (request.args.get('end') or '').strip()
    if bool(start_value) != bool(end_value):
        flash('Vui lòng chọn cả ngày bắt đầu và ngày kết thúc.', 'danger')
        return redirect(url_for('customer_location_statistics'))

    if start_value:
        try:
            start_date = datetime.strptime(start_value, '%Y-%m-%d').date()
            end_date = datetime.strptime(end_value, '%Y-%m-%d').date()
        except ValueError:
            flash('Mốc thời gian không hợp lệ.', 'danger')
            return redirect(url_for('customer_location_statistics'))
        if start_date.strftime('%Y-%m-%d') != start_value or end_date.strftime('%Y-%m-%d') != end_value:
            flash('Mốc thời gian không hợp lệ.', 'danger')
            return redirect(url_for('customer_location_statistics'))
        if end_date < start_date:
            flash('Ngày kết thúc phải sau hoặc bằng ngày bắt đầu.', 'danger')
            return redirect(url_for('customer_location_statistics'))
        if end_date > today:
            flash('Ngày kết thúc không thể sau hôm nay.', 'danger')
            return redirect(url_for('customer_location_statistics'))
    else:
        start_date = datetime(today.year, today.month, 1).date()
        end_date = today
        start_value = start_date.strftime('%Y-%m-%d')
        end_value = end_date.strftime('%Y-%m-%d')

    start_datetime = datetime.combine(start_date, datetime.min.time())
    end_datetime = datetime.combine(end_date + timedelta(days=1), datetime.min.time())
    date_filter = (
        Customer.created_at >= start_datetime,
        Customer.created_at < end_datetime,
    )
    location_key = func.coalesce(func.nullif(func.trim(Customer.location), ''), '')
    location_query = visible_customer_query().filter(*date_filter)
    location_rows = location_query.with_entities(
        location_key,
        func.count(Customer.id),
    ).group_by(location_key).order_by(
        func.count(Customer.id).desc(),
        location_key.asc(),
    ).all()
    max_location_count = max((row[1] for row in location_rows), default=0)
    location_statistics = [
        {
            'value': value or '',
            'label': value or 'Chưa cập nhật nơi ở',
            'count': count,
            'bar_height': (
                round(count / max_location_count * 100, 1)
                if max_location_count else 0
            ),
        }
        for value, count in location_rows
    ]

    location_selected = 'location' in request.args
    selected_location = request.args.get('location', '')
    customer_pagination = None
    previous_page_url = None
    next_page_url = None
    if location_selected:
        detail_query = location_query.filter(location_key == selected_location)
        customers_page = max(request.args.get('customers_page', 1, type=int), 1)
        customer_pagination = detail_query.options(
            selectinload(Customer.assigned_user),
        ).order_by(
            Customer.created_at.desc(),
            Customer.id.desc(),
        ).paginate(page=customers_page, per_page=50, error_out=False)
        page_args = {
            'location': selected_location,
            'start': start_value,
            'end': end_value,
        }
        if customer_pagination.has_prev:
            page_args['customers_page'] = customer_pagination.prev_num
            previous_page_url = url_for('customer_location_statistics', **page_args)
        if customer_pagination.has_next:
            page_args['customers_page'] = customer_pagination.next_num
            next_page_url = url_for('customer_location_statistics', **page_args)

    return render_template(
        'customer_location_statistics.html',
        customer_count=location_query.count(),
        location_statistics=location_statistics,
        start_value=start_value,
        end_value=end_value,
        interval_label=(
            f'{start_date.strftime("%d/%m/%Y")} - {end_date.strftime("%d/%m/%Y")}'
        ),
        location_selected=location_selected,
        selected_location=selected_location,
        selected_location_label=(
            selected_location or 'Chưa cập nhật nơi ở'
        ),
        customer_pagination=customer_pagination,
        previous_page_url=previous_page_url,
        next_page_url=next_page_url,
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
    now = datetime.utcnow()
    base_query = visible_reminder_query()
    overdue_query = base_query.filter(
        Reminder.status == 'pending',
        Reminder.due_at.isnot(None),
        Reminder.due_at < now,
    )
    reminder_stats = {
        'pending': base_query.filter(Reminder.status == 'pending').count(),
        'overdue': overdue_query.count(),
        'done': base_query.filter(Reminder.status == 'done').count(),
    }
    reminder_filter = request.args.get('filter', 'all')
    if reminder_filter not in {'all', 'pending', 'overdue', 'done'}:
        reminder_filter = 'all'
    query = base_query
    if reminder_filter == 'pending':
        query = query.filter(Reminder.status == 'pending')
    elif reminder_filter == 'overdue':
        query = overdue_query
    elif reminder_filter == 'done':
        query = query.filter(Reminder.status == 'done')

    page = max(request.args.get('page', 1, type=int), 1)
    pagination = query.order_by(
        Reminder.due_at.is_(None),
        Reminder.due_at.asc(),
        Reminder.created_at.desc(),
    ).paginate(page=page, per_page=50, error_out=False)
    return render_template(
        'reminders.html',
        reminders=pagination.items,
        pagination=pagination,
        reminder_stats=reminder_stats,
        reminder_filter=reminder_filter,
        now=now,
    )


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
    customer_query = base_query

    if q:
        search_filters = [
            Customer.name.contains(q),
            Customer.phone.contains(q),
            Customer.facebook_id.contains(q),
            Customer.email.contains(q),
            Customer.tags.contains(q),
            Customer.orders.any(Order.code.contains(q)),
        ]
        phone_digits = re.sub(r'[^0-9]', '', q)
        if len(phone_digits) >= 6:
            phone_terms = {phone_digits}
            if phone_digits.startswith('0'):
                phone_terms.add(phone_digits[1:])
            elif phone_digits.startswith('84') and len(phone_digits) > 2:
                phone_terms.add('0' + phone_digits[2:])
            normalized_phone = normalized_customer_phone_expression()
            search_filters.extend(
                normalized_phone.contains(term)
                for term in phone_terms if len(term) >= 6
            )
        customer_query = customer_query.filter(db.or_(*search_filters))

    page = max(request.args.get('page', 1, type=int), 1)
    pagination = customer_query.options(
        selectinload(Customer.assigned_user),
    ).order_by(*customer_sort_order(sort)).paginate(
        page=page, per_page=50, error_out=False,
    )
    facebook_customer_count = customer_query.filter(
        Customer.source == 'facebook',
    ).count()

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
    is_admin = current_user().role == 'admin'
    sales_users = (
        visible_user_query().filter(
            User.role == 'sales',
            User.is_active.is_(True),
        ).order_by(User.username).all()
        if is_admin else []
    )
    return render_template(
        'customers.html', customers=pagination.items, pagination=pagination,
        customer_count=pagination.total, facebook_customer_count=facebook_customer_count,
        customer_stats=customer_stats, q=q, sync_job_id=sync_job_id, sort=sort,
        is_admin=is_admin, sales_users=sales_users,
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
        add_customer_notification(
            c,
            'customer_created',
            'Có khách hàng mới',
            f'{c.name} vừa được thêm vào CRM.',
        )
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
        'deposit_amount': 'FLOAT DEFAULT 0',
        'paid_amount': 'FLOAT DEFAULT 0',
        'sales_user_id': 'INTEGER',
        'commission_override': 'FLOAT',
        'commission_override_reason': 'TEXT',
        'commission_override_by': 'INTEGER',
        'commission_override_at': 'DATETIME',
        'points_awarded': 'INTEGER DEFAULT 0',
        'production_sent_at': 'TIMESTAMP' if db.engine.dialect.name == 'postgresql' else 'DATETIME',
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


def ensure_order_payment_columns():
    if 'order_payment' not in inspect(db.engine).get_table_names():
        return
    columns = {column['name'] for column in inspect(db.engine).get_columns('order_payment')}
    if 'installment' not in columns:
        db.session.execute(text(
            "ALTER TABLE order_payment ADD COLUMN installment VARCHAR(20) NOT NULL DEFAULT 'full'"
        ))
        db.session.commit()


def ensure_sales_product_cost_schema():
    inspector = inspect(db.engine)
    if 'sales_product_cost' not in inspector.get_table_names():
        return

    columns = {column['name']: column for column in inspector.get_columns('sales_product_cost')}
    missing_columns = {
        'employee_code': 'VARCHAR(120)',
        'unit': 'VARCHAR(50)',
    }
    missing_columns = {
        name: column_type
        for name, column_type in missing_columns.items()
        if name not in columns
    }
    if missing_columns:
        row_count = db.session.execute(
            text('SELECT count(*) FROM sales_product_cost')
        ).scalar()
        if row_count:
            raise RuntimeError(
                'sales_product_cost contains legacy rows and needs a reviewed migration '
                'before commission settings can start.'
            )
        if db.engine.dialect.name == 'postgresql':
            for name, column_type in missing_columns.items():
                db.session.execute(text(
                    f'ALTER TABLE sales_product_cost ADD COLUMN {name} {column_type}'
                ))
            if 'sales_user_id' in columns and not columns['sales_user_id']['nullable']:
                db.session.execute(text(
                    'ALTER TABLE sales_product_cost ALTER COLUMN sales_user_id DROP NOT NULL'
                ))
            for name in missing_columns:
                db.session.execute(text(
                    f'ALTER TABLE sales_product_cost ALTER COLUMN {name} SET NOT NULL'
                ))
            db.session.commit()
        elif db.engine.dialect.name == 'sqlite':
            db.session.execute(text('DROP TABLE sales_product_cost'))
            db.session.commit()
            db.metadata.create_all(bind=db.engine, tables=[SalesProductCost.__table__])
        else:
            raise RuntimeError(
                'Automatic migration for the legacy sales_product_cost schema '
                f'is not supported on {db.engine.dialect.name}.'
            )

    if db.engine.dialect.name == 'postgresql':
        unique_constraints = {
            constraint['name']
            for constraint in inspect(db.engine).get_unique_constraints('sales_product_cost')
        }
        constraint_name = 'uq_sales_product_cost_employee_product_unit'
        if constraint_name not in unique_constraints:
            db.session.execute(text(
                'ALTER TABLE sales_product_cost ADD CONSTRAINT '
                'uq_sales_product_cost_employee_product_unit '
                'UNIQUE (organization_id, employee_code, product_code, unit)'
            ))
        index_names = {
            index['name'] for index in inspect(db.engine).get_indexes('sales_product_cost')
        }
        if 'ix_sales_product_cost_employee_code' not in index_names:
            db.session.execute(text(
                'CREATE INDEX ix_sales_product_cost_employee_code '
                'ON sales_product_cost (employee_code)'
            ))
        db.session.commit()


def normalize_commission_unit(value):
    normalized = unicodedata.normalize('NFKD', (value or '').strip().casefold())
    normalized = ''.join(char for char in normalized if not unicodedata.combining(char))
    normalized = normalized.replace('đ', 'd')
    normalized = re.sub(r'\s+', ' ', normalized).strip()
    normalized = re.sub(r'(?<=\d)\s+(?=[a-z])', '', normalized)
    if normalized in {'l', 'lit', 'litre', 'litres', 'liter', 'liters'}:
        return 'lit'
    if normalized in {'kilogram', 'kilograms'}:
        return 'kg'
    return normalized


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


def calculate_order_commission_breakdown(
    order,
    cost_price_overrides=None,
    cost_price_units=None,
):
    cost_price_overrides = cost_price_overrides or {}
    cost_price_units = cost_price_units or {}
    if not order.items:
        return {
            'commission': None,
            'missing_items': 1,
            'lines': [],
            'subtotal': 0,
            'discount': 0,
            'net_revenue': 0,
            'total_cost': None,
        }

    zero = Decimal('0')
    subtotal = sum(
        (
            max(Decimal(str(item.quantity or 0)), zero)
            * max(Decimal(str(item.unit_price or 0)), zero)
            for item in order.items
        ),
        zero,
    )
    discount = min(
        max(Decimal(str(order.discount_amount or 0)), zero),
        subtotal,
    )
    commission = zero
    missing_items = 0
    net_revenue_total = zero
    total_cost = zero
    lines = []
    for item in order.items:
        quantity = max(Decimal(str(item.quantity or 0)), zero)
        unit_price = max(Decimal(str(item.unit_price or 0)), zero)
        gross = quantity * unit_price
        allocated_discount = discount * gross / subtotal if subtotal > 0 else zero
        net_revenue = max(gross - allocated_discount, zero)
        item_id = getattr(item, 'id', None)
        cost_price = (
            cost_price_overrides[item_id]
            if item_id in cost_price_overrides
            else item.cost_price_snapshot
        )
        cost_total = None
        line_commission = None
        if cost_price is None:
            missing_items += 1
        else:
            cost_total = quantity * max(Decimal(str(cost_price)), zero)
            line_commission = max(net_revenue - cost_total, zero)
            commission += line_commission
            total_cost += cost_total
        net_revenue_total += net_revenue
        lines.append({
            'item': item,
            'quantity': quantity,
            'unit_price': unit_price,
            'gross_revenue': gross,
            'allocated_discount': allocated_discount,
            'net_revenue': net_revenue,
            'cost_price': cost_price,
            'cost_price_unit': (
                cost_price_units.get(item_id) or getattr(item, 'unit', '') or ''
            ),
            'cost_total': cost_total,
            'commission': line_commission,
        })

    if subtotal <= zero:
        return {
            'commission': None,
            'missing_items': len(order.items),
            'lines': lines,
            'subtotal': subtotal,
            'discount': discount,
            'net_revenue': net_revenue_total,
            'total_cost': total_cost if not missing_items else None,
        }
    rounded_commission = int(
        commission.quantize(Decimal('1'), rounding=ROUND_HALF_UP),
    )
    return {
        'commission': None if missing_items else rounded_commission,
        'missing_items': missing_items,
        'lines': lines,
        'subtotal': subtotal,
        'discount': discount,
        'net_revenue': net_revenue_total,
        'total_cost': total_cost if not missing_items else None,
    }


def calculate_order_commission_amount(order):
    calculation = calculate_order_commission_breakdown(order)
    return {
        'commission': calculation['commission'],
        'missing_items': calculation['missing_items'],
    }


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
    calculation = calculate_order_commission_amount(order)
    if calculation['commission'] is None:
        return {
            'status': 'missing_cost',
            'commission': None,
            'missing_items': calculation['missing_items'],
        }
    return {'status': 'calculated', **calculation}


def parse_commission_amount(value):
    normalized = re.sub(r'[^0-9.,+-]', '', (value or '').strip())
    if not normalized or normalized.startswith('-'):
        return None

    last_separator = max(normalized.rfind('.'), normalized.rfind(','))
    if last_separator < 0:
        integer_part, decimal_part = normalized, ''
    else:
        separator = normalized[last_separator]
        other_separator = ',' if separator == '.' else '.'
        integer_text = normalized[:last_separator]
        decimal_part = normalized[last_separator + 1:]
        if other_separator in integer_text:
            integer_part = integer_text.replace(other_separator, '').replace(separator, '')
        elif integer_text.count(separator) > 0:
            groups = integer_text.split(separator)
            if all(len(group) == 3 for group in groups[1:]) and len(decimal_part) == 3:
                integer_part = ''.join(groups) + decimal_part
                decimal_part = ''
            else:
                integer_part = ''.join(groups)
        elif len(decimal_part) == 3:
            integer_part = integer_text + decimal_part
            decimal_part = ''
        else:
            integer_part = integer_text

    try:
        parsed = Decimal(integer_part + ('.' + decimal_part if decimal_part else ''))
    except InvalidOperation:
        return None
    if not parsed.is_finite() or parsed < 0:
        return None
    try:
        return int(parsed.quantize(Decimal('1'), rounding=ROUND_HALF_UP))
    except InvalidOperation:
        return None


def parse_commission_quantity(value):
    normalized = re.sub(r'[^0-9.,+-]', '', (value or '').strip())
    if not normalized or normalized.startswith('-'):
        return None
    if ',' in normalized or '.' in normalized:
        separator = max(normalized.rfind('.'), normalized.rfind(','))
        integer_part = re.sub(r'[.,]', '', normalized[:separator])
        decimal_part = normalized[separator + 1:]
        normalized = integer_part + ('.' + decimal_part if decimal_part else '')
    try:
        parsed = float(normalized)
    except ValueError:
        return None
    return parsed if math.isfinite(parsed) and parsed > 0 else None


def _commission_image_cell_text(image, box):
    left, top, right, bottom = box
    crop = ImageOps.autocontrast(
        image.crop((left + 2, top + 2, right - 2, bottom - 2)),
    )
    if crop.width < 1 or crop.height < 1:
        return ''
    scale = max(2, min(5, 120 // crop.height))
    crop = crop.resize(
        (crop.width * scale, crop.height * scale),
        Image.Resampling.LANCZOS,
    )
    crop = ImageOps.expand(crop, border=4, fill=255)
    return pytesseract.image_to_string(
        crop,
        lang='vie+eng',
        config='--psm 7',
    ).strip()


def _commission_image_horizontal_rules(image):
    width, height = image.size
    dark_threshold = 145
    rules = []
    for y in range(height):
        histogram = image.crop((0, y, width, y + 1)).histogram()
        if sum(histogram[:dark_threshold]) >= width * 0.65:
            rules.append(y)
    groups = []
    for y in rules:
        if not groups or y > groups[-1][-1] + 2:
            groups.append([y])
        else:
            groups[-1].append(y)
    return [round(sum(group) / len(group)) for group in groups]


def _commission_image_vertical_rules(image, top, bottom):
    width = image.width
    height = bottom - top
    dark_threshold = 145
    rule_positions = []
    pixels = image.load()
    for x in range(width):
        longest_run = 0
        current_run = 0
        for y in range(top, bottom):
            left = max(0, x - 1)
            right = min(width - 1, x + 1)
            if any(pixels[column, y] < dark_threshold for column in range(left, right + 1)):
                current_run += 1
                longest_run = max(longest_run, current_run)
            else:
                current_run = 0
        if longest_run >= height * 0.65:
            rule_positions.append(x)
    groups = []
    for x in rule_positions:
        if not groups or x > groups[-1][-1] + 2:
            groups.append([x])
        else:
            groups[-1].append(x)
    return [round(sum(group) / len(group)) for group in groups]


def read_commission_cost_image(image_file):
    image_bytes = image_file.read()
    if not image_bytes:
        raise ValueError('Hãy chọn ảnh đơn giá vốn cần đọc.')
    try:
        with Image.open(io.BytesIO(image_bytes)) as uploaded_image:
            image_format = uploaded_image.format
            width, height = uploaded_image.size
            uploaded_image.verify()
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as error:
        raise ValueError('Tệp tải lên không phải ảnh hợp lệ hoặc ảnh bị lỗi.') from error
    if image_format not in {'JPEG', 'PNG', 'WEBP'}:
        raise ValueError('Chỉ hỗ trợ ảnh JPG, PNG hoặc WebP.')
    if width * height > 20_000_000:
        raise ValueError('Ảnh quá lớn. Vui lòng giảm kích thước ảnh xuống dưới 20 megapixel.')

    try:
        with Image.open(io.BytesIO(image_bytes)) as uploaded_image:
            image = ImageOps.autocontrast(uploaded_image.convert('L'))
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as error:
        raise ValueError('Không thể xử lý ảnh đã tải lên.') from error

    if max(image.size) > 3000:
        image.thumbnail((3000, 3000), Image.Resampling.LANCZOS)

    horizontal_rules = _commission_image_horizontal_rules(image)
    min_band_height = max(24, int(image.height * 0.035))
    max_band_height = min(240, int(image.height * 0.45))
    table_candidates = []
    for start_index in range(len(horizontal_rules) - 2):
        top = horizontal_rules[start_index]
        bottom = horizontal_rules[start_index + 2]
        if not min_band_height <= bottom - top <= max_band_height:
            continue
        columns = _commission_image_vertical_rules(image, top, bottom)
        if len(columns) >= 4:
            table_candidates.append((len(columns), top, start_index, columns))
    if not table_candidates:
        raise ValueError(
            'Không nhận diện được bảng sản phẩm. Hãy tải ảnh rõ nét, chụp thẳng và có đường kẻ bảng.'
        )

    table_candidates.sort(key=lambda row: (-row[0], row[1]))
    _, table_top, header_index, columns = table_candidates[0]
    header_bottom = horizontal_rules[header_index + 1]
    headers = [
        normalize_commission_header(_commission_image_cell_text(
            image,
            (columns[index], table_top, columns[index + 1], header_bottom),
        ))
        for index in range(len(columns) - 1)
    ]

    def find_header(predicate):
        return next(
            (index for index, header in enumerate(headers) if predicate(header)),
            None,
        )

    product_column = find_header(
        lambda value: 'ten_hang' in value or 'san_pham' in value or 'product' in value
    )
    unit_column = find_header(
        lambda value: value == 'dvt' or 'don_vi_tinh' in value
    )
    price_column = find_header(
        lambda value: 'don_gia' in value or 'gia_von' in value or 'gia_nhap' in value
    )
    code_column = find_header(
        lambda value: 'ma_hang' in value or 'ma_san_pham' in value or value == 'code'
    )
    quantity_column = find_header(
        lambda value: value == 'sl' or 'so_luong' in value or 'quantity' in value
    )
    total_column = find_header(
        lambda value: 'thanh_tien' in value or 'tong_gia' in value or 'tong_tien' in value
    )
    if product_column is None or unit_column is None or price_column is None:
        raise ValueError(
            'Không nhận diện được cột tên hàng, đơn vị tính hoặc đơn giá trên ảnh.'
        )

    rows = []
    footer_start_index = len(horizontal_rules) - 1
    for row_index in range(header_index + 1, len(horizontal_rules) - 1):
        top = horizontal_rules[row_index]
        bottom = horizontal_rules[row_index + 1]
        if bottom - top > max(80, image.height * 0.15):
            footer_start_index = row_index
            break
        vertical_rules = _commission_image_vertical_rules(image, top, bottom)
        if sum(
            any(abs(rule - expected) <= 3 for rule in vertical_rules)
            for expected in columns
        ) < len(columns) - 1:
            footer_start_index = row_index
            break

        def cell_text(column_index):
            if column_index is None:
                return ''
            return _commission_image_cell_text(
                image,
                (
                    columns[column_index],
                    top,
                    columns[column_index + 1],
                    bottom,
                ),
            )

        product_name = cell_text(product_column)
        unit = cell_text(unit_column)
        unit_price = parse_commission_amount(cell_text(price_column))
        quantity = (
            parse_commission_quantity(cell_text(quantity_column))
            if quantity_column is not None else None
        )
        line_total = (
            parse_commission_amount(cell_text(total_column))
            if total_column is not None else None
        )
        product_code = cell_text(code_column)
        if not product_name or (unit_price is None and line_total is None):
            continue
        if unit_price is None and line_total is not None and quantity:
            unit_price = line_total / quantity
        if unit_price is None:
            continue
        if not quantity:
            quantity = (
                line_total / unit_price
                if line_total is not None and unit_price > 0 else 1
            )
        if line_total is None:
            line_total = unit_price * quantity
        rows.append({
            'product_code': product_code,
            'product_name': product_name,
            'unit': unit,
            'quantity': quantity,
            'unit_price': unit_price,
            'line_total': line_total,
            'cost_price': unit_price,
            'discount_allocated': 0,
        })

    if not rows:
        raise ValueError(
            'Ảnh có bảng nhưng chưa đọc được dòng sản phẩm và đơn giá. Hãy dùng ảnh rõ hơn hoặc nhập giá vốn thủ công.'
        )

    footer_text = []
    for row_index in range(
        footer_start_index,
        min(len(horizontal_rules) - 1, footer_start_index + 6),
    ):
        top = horizontal_rules[row_index]
        bottom = horizontal_rules[row_index + 1]
        if bottom - top > max(100, image.height * 0.18):
            break
        footer_text.append(_commission_image_cell_text(
            image,
            (columns[0], top, columns[-1], bottom),
        ))
    discount_amount = 0
    vat_label = ''
    for line in footer_text:
        normalized_line = normalize_commission_header(line)
        amounts = re.findall(r'(?<!\d)\d[\d.,]*', line)
        if (
            discount_amount == 0
            and amounts
            and ('chiet_khau' in normalized_line or 'giam_tru' in normalized_line)
        ):
            discount_amount = parse_commission_amount(amounts[-1]) or 0
        if not vat_label and (
            'thue_gtgt' in normalized_line or 'vat' in normalized_line
        ):
            rate_match = re.search(r'(\d+(?:[.,]\d+)?)\s*%', line)
            vat_label = f'Thuế GTGT {rate_match.group(1)}%' if rate_match else 'Có dòng thuế GTGT'

    subtotal = sum(row['line_total'] for row in rows)
    allocated_discount = min(discount_amount, subtotal)
    if subtotal > 0 and allocated_discount > 0:
        for row in rows:
            row_discount = allocated_discount * row['line_total'] / subtotal
            row['discount_allocated'] = round(row_discount)
            row['cost_price'] = round(max(
                row['unit_price'] - row_discount / row['quantity'],
                0,
            ))
    return {
        'rows': rows,
        'discount_amount': allocated_discount,
        'vat_label': vat_label,
    }


def match_commission_cost_rows(order_items, cost_rows):
    matches = {item.id: None for item in order_items}
    candidate_rows_by_item = defaultdict(list)
    candidate_items_by_row = defaultdict(list)
    for item in order_items:
        item_code = normalize_commission_header(item.product_code or '')
        item_name = normalize_commission_header(item.product_name or '')
        item_unit = normalize_commission_unit(item.unit or '')
        if not item_unit or (not item_code and not item_name):
            continue
        for row_index, row in enumerate(cost_rows):
            row_code = normalize_commission_header(row.get('product_code') or '')
            row_name = normalize_commission_header(row.get('product_name') or '')
            row_unit = normalize_commission_unit(row.get('unit') or '')
            if not row_unit or item_unit != row_unit:
                continue
            if item_code and row_code:
                identity_matches = item_code == row_code
            else:
                identity_matches = bool(item_name and row_name and item_name == row_name)
            if identity_matches:
                candidate_rows_by_item[item.id].append(row_index)
                candidate_items_by_row[row_index].append(item.id)

    for item in order_items:
        row_indexes = candidate_rows_by_item.get(item.id, [])
        if len(row_indexes) != 1:
            continue
        row_index = row_indexes[0]
        if len(candidate_items_by_row[row_index]) == 1:
            matches[item.id] = cost_rows[row_index]
    return matches


def suggest_commission_cost_row_indexes(item, cost_rows):
    item_code = normalize_commission_header(item.product_code or '')
    item_name = normalize_commission_header(item.product_name or '')
    suggestions = []
    for row_index, row in enumerate(cost_rows):
        row_code = normalize_commission_header(row.get('product_code') or '')
        row_name = normalize_commission_header(row.get('product_name') or '')
        if item_code and row_code:
            if item_code != row_code:
                continue
            score = 2.0
        else:
            score = difflib.SequenceMatcher(None, item_name, row_name).ratio()
            if score < 0.2:
                continue
        unit_matches = bool(
            normalize_commission_unit(item.unit or '')
            and normalize_commission_unit(row.get('unit') or '')
            and normalize_commission_unit(item.unit or '')
            == normalize_commission_unit(row.get('unit') or '')
        )
        suggestions.append((not unit_matches, -score, row_index))
    return [
        row_index
        for _, _, row_index in sorted(suggestions)[:3]
    ]


def commission_order_items_fingerprint(order):
    item_data = [
        [
            item.id,
            item.product_code or '',
            item.product_name,
            item.unit or '',
            format(item.quantity, '.12g'),
            format(item.unit_price, '.12g'),
            (
                None if item.cost_price_snapshot is None
                else format(item.cost_price_snapshot, '.12g')
            ),
        ]
        for item in order.items
    ]
    return hashlib.sha256(
        json.dumps(item_data, ensure_ascii=True, separators=(',', ':')).encode('utf-8')
    ).hexdigest()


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
    payment_filter = request.args.get('payment', 'all')
    if payment_filter not in {'all', 'unpaid', 'partial', 'paid'}:
        payment_filter = 'all'

    base_query = Order.query.join(Customer).filter(
        Order.organization_id == active_organization_id(),
        Customer.id.in_(visible_customer_query().with_entities(Customer.id)),
    )
    query = base_query
    if status:
        query = query.filter(Order.status == status)
    if q:
        query = query.filter(db.or_(Order.code.contains(q), Customer.name.contains(q), Customer.phone.contains(q)))
    if payment_filter == 'unpaid':
        query = query.filter(Order.paid_amount <= 0)
    elif payment_filter == 'partial':
        query = query.filter(
            Order.paid_amount > 0,
            Order.paid_amount < Order.total_amount,
        )
    elif payment_filter == 'paid':
        query = query.filter(Order.paid_amount >= Order.total_amount)

    statuses = [
        item[0] for item in base_query.with_entities(Order.status)
        .distinct().order_by(Order.status).all()
    ]
    page = max(request.args.get('page', 1, type=int), 1)
    pagination = query.options(
        selectinload(Order.customer),
        selectinload(Order.items),
    ).order_by(
        Order.created_at.desc(),
        Order.id.desc(),
    ).paginate(page=page, per_page=50, error_out=False)
    return render_template(
        'orders.html',
        orders=pagination.items,
        pagination=pagination,
        statuses=statuses,
        status=status,
        q=q,
        payment_filter=payment_filter,
    )


ORDER_STATUSES = ('Mới', 'Đang xử lý', 'Đang giao', 'Hoàn tất', 'Đã hủy', 'Đã gửi sản xuất')


def parse_order_number(value, label):
    try:
        number = float(value or 0)
    except (TypeError, ValueError) as error:
        raise ValueError(f'{label} phải là số hợp lệ.') from error
    if not math.isfinite(number) or number < 0:
        raise ValueError(f'{label} phải là số không âm hợp lệ.')
    return number


def parse_vnd_amount(value, label):
    if isinstance(value, bool):
        raise ValueError(f'{label} phải là số hợp lệ.')
    try:
        amount = Decimal(str(value or 0))
    except (InvalidOperation, TypeError, ValueError) as error:
        raise ValueError(f'{label} phải là số hợp lệ.') from error
    if not amount.is_finite() or amount < 0:
        raise ValueError(f'{label} phải là số không âm hợp lệ.')
    try:
        rounded_amount = amount.quantize(Decimal('1'), rounding=ROUND_HALF_UP)
    except InvalidOperation as error:
        raise ValueError(f'{label} vượt quá giới hạn cho phép.') from error
    if rounded_amount > MAX_VND_AMOUNT:
        raise ValueError(f'{label} vượt quá giới hạn cho phép.')
    return int(rounded_amount)


def parse_discount_percentage(value):
    if isinstance(value, bool):
        raise ValueError('Chiết khấu phải là phần trăm từ 0 đến 100.')
    try:
        percentage = Decimal(str(value or 0))
    except (InvalidOperation, TypeError, ValueError) as error:
        raise ValueError('Chiết khấu phải là phần trăm hợp lệ.') from error
    if not percentage.is_finite() or percentage < 0 or percentage > 100:
        raise ValueError('Chiết khấu phải nằm trong khoảng 0 đến 100%.')
    return percentage


def calculate_order_subtotal(items):
    return sum(
        (
            Decimal(str(item.quantity or 0))
            * Decimal(str(item.unit_price or 0))
            for item in items
        ),
        Decimal('0'),
    )


def calculate_discount_amount(items, percentage):
    percentage = parse_discount_percentage(percentage)
    subtotal = calculate_order_subtotal(items)
    try:
        amount = (subtotal * percentage / Decimal('100')).quantize(
            Decimal('1'),
            rounding=ROUND_HALF_UP,
        )
    except InvalidOperation as error:
        raise ValueError('Chiết khấu vượt quá giới hạn cho phép.') from error
    if amount > MAX_VND_AMOUNT:
        raise ValueError('Chiết khấu vượt quá giới hạn cho phép.')
    return int(amount)


def order_discount_percentage(items, discount_amount):
    subtotal = calculate_order_subtotal(items)
    if subtotal <= 0:
        return Decimal('0')
    percentage = (
        Decimal(str(discount_amount or 0)) * Decimal('100') / subtotal
    ).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    return min(percentage, Decimal('100'))


def calculate_order_total(items, discount_amount, vat_amount):
    subtotal = calculate_order_subtotal(items)
    total = max(
        subtotal - Decimal(str(discount_amount or 0)) + Decimal(str(vat_amount or 0)),
        Decimal('0'),
    )
    if total > MAX_VND_AMOUNT:
        raise ValueError('Tổng tiền vượt quá giới hạn cho phép.')
    try:
        return int(total.quantize(Decimal('1'), rounding=ROUND_HALF_UP))
    except InvalidOperation as error:
        raise ValueError('Tổng tiền vượt quá giới hạn cho phép.') from error


def parse_order_items(form):
    fields = (
        form.getlist('product_code'),
        form.getlist('product_name'),
        form.getlist('unit'),
        form.getlist('quantity'),
        form.getlist('unit_price'),
    )
    if len({len(values) for values in fields}) != 1:
        raise ValueError('Thông tin sản phẩm không đầy đủ. Vui lòng tải lại biểu mẫu.')

    items = []
    for code, name, unit, quantity, unit_price in zip(*fields):
        code = code.strip()
        name = name.strip()
        unit = unit.strip()
        if not name:
            continue
        if len(code) > 100 or len(name) > 300 or len(unit) > 50:
            raise ValueError('Mã hàng, tên sản phẩm hoặc đơn vị tính quá dài.')
        items.append(OrderItem(
            product_code=code,
            product_name=name,
            unit=unit,
            quantity=parse_order_number(quantity, 'Số lượng'),
            unit_price=parse_vnd_amount(unit_price, 'Đơn giá'),
        ))
    if not items:
        raise ValueError('Hãy nhập ít nhất một sản phẩm.')
    return items


def normalize_order_phone(phone):
    digits = re.sub(r'\D', '', str(phone or ''))
    if digits.startswith('0084') and len(digits) in {13, 14}:
        digits = '0' + digits[4:]
    elif digits.startswith('84') and len(digits) in {11, 12}:
        digits = '0' + digits[2:]
    if not 10 <= len(digits) <= 12:
        return '', set()
    variants = {digits}
    if digits.startswith('0'):
        variants.add('84' + digits[1:])
        variants.add('0084' + digits[1:])
    return digits, variants


def find_customer_for_order_phone(phone):
    _, phone_variants = normalize_order_phone(phone)
    if not phone_variants:
        return None
    matches = Customer.query.filter(
        Customer.organization_id == active_organization_id(),
        normalized_customer_phone_expression().in_(phone_variants),
    ).order_by(Customer.id).all()
    if len(matches) > 1:
        raise ValueError(
            'Có nhiều hồ sơ dùng số điện thoại này; vui lòng nhờ quản trị viên kiểm tra.',
        )
    if matches and not visible_customer_query().filter(
        Customer.id == matches[0].id,
    ).first():
        raise ValueError(
            'Không thể tự động ghép hồ sơ theo số điện thoại này; vui lòng nhờ quản trị viên kiểm tra.',
        )
    return matches[0] if matches else None


@app.route(
    '/orders/create',
    defaults={'customer_id': None},
    methods=['GET', 'POST'],
)
@app.route('/orders/create/<int:customer_id>', methods=['GET', 'POST'])
def create_order(customer_id):
    customer = (
        get_visible_customer(customer_id)
        if customer_id is not None else None
    )
    direct_customer_values = None
    if request.method == 'POST' and customer is None:
        customer_name = (request.form.get('customer_name') or '').strip()
        raw_phone = (request.form.get('customer_phone') or '').strip()
        customer_phone = sanitize_customer_phone(raw_phone)
        customer_email = (request.form.get('customer_email') or '').strip()
        if not customer_name:
            flash('Vui lòng nhập tên khách hàng.', 'danger')
            return redirect(url_for('create_order'))
        if len(customer_name) > 200 or len(customer_email) > 200 or len(customer_phone) > 50:
            flash('Tên, số điện thoại hoặc email vượt quá độ dài cho phép.', 'danger')
            return redirect(url_for('create_order'))
        if raw_phone and not customer_phone and is_configured_hotline_number(raw_phone):
            flash('Vui lòng nhập số điện thoại của khách, không dùng hotline công ty.', 'danger')
            return redirect(url_for('create_order'))
        if customer_phone and not normalize_order_phone(customer_phone)[0]:
            flash('Số điện thoại khách hàng không hợp lệ.', 'danger')
            return redirect(url_for('create_order'))
        direct_customer_values = {
            'name': customer_name,
            'phone': customer_phone,
            'email': customer_email,
        }
    if request.method == 'POST':
        try:
            discount_percentage = parse_discount_percentage(
                request.form.get('discount_percentage'),
            )
            vat_amount = parse_vnd_amount(request.form.get('vat_amount'), 'VAT')
            deposit_amount = parse_vnd_amount(
                request.form.get('deposit_amount'), 'Tiền đặt cọc',
            )
        except ValueError as error:
            flash(str(error), 'danger')
            return redirect(url_for('create_order', customer_id=customer_id))
        items = []
        for code, name, unit, qty, price in zip(request.form.getlist('product_code'), request.form.getlist('product_name'), request.form.getlist('unit'), request.form.getlist('quantity'), request.form.getlist('unit_price')):
            if not name.strip():
                continue
            try:
                item = OrderItem(
                    product_code=code.strip(),
                    product_name=name.strip(),
                    unit=unit.strip(),
                    quantity=parse_order_number(qty, 'Số lượng'),
                    unit_price=parse_vnd_amount(price, 'Đơn giá'),
                )
            except ValueError as error:
                flash(str(error), 'danger')
                return redirect(url_for('create_order', customer_id=customer_id))
            items.append(item)
        if not items:
            flash('Hãy nhập ít nhất một sản phẩm.', 'danger')
            return redirect(url_for('create_order', customer_id=customer_id))
        try:
            discount_amount = calculate_discount_amount(
                items,
                discount_percentage,
            )
            total_amount = calculate_order_total(
                items, discount_amount, vat_amount,
            )
            if deposit_amount > total_amount:
                raise ValueError('Tiền đặt cọc không được lớn hơn tổng tiền đơn.')
        except ValueError as error:
            flash(str(error), 'danger')
            return redirect(url_for('create_order', customer_id=customer_id))
        customer_created = False
        if customer is None:
            try:
                customer = find_customer_for_order_phone(
                    direct_customer_values['phone'],
                )
            except ValueError as error:
                flash(str(error), 'danger')
                return redirect(url_for('create_order'))
            if customer is None:
                customer = Customer(
                    organization_id=active_organization_id(),
                    name=direct_customer_values['name'],
                    phone=direct_customer_values['phone'] or None,
                    email=direct_customer_values['email'] or None,
                    location=(request.form.get('delivery_address') or '').strip() or None,
                    assigned_user_id=(
                        current_user().id if current_user().role == 'sales'
                        else None
                    ),
                )
                db.session.add(customer)
                db.session.flush()
                record_audit(
                    'customer.create',
                    'Customer',
                    customer.id,
                    {'source': 'order.create'},
                )
                add_customer_notification(
                    customer,
                    'customer_created',
                    'Có khách hàng mới',
                    f'{customer.name} vừa được thêm vào CRM.',
                )
                customer_created = True
        order = Order(
            organization_id=active_organization_id(),
            customer_id=customer.id,
            code=f"DH{datetime.utcnow():%Y%m%d%H%M%S%f}{customer.id}",
            total_amount=total_amount,
            status=request.form.get('status') or 'Mới',
            note=request.form.get('note', '').strip(),
            delivery_address=request.form.get('delivery_address', '').strip(),
            payment_details=request.form.get('payment_details', '').strip(),
            discount_amount=max(discount_amount, 0), vat_amount=max(vat_amount, 0),
            deposit_amount=deposit_amount,
            paid_amount=0,
            sales_user_id=(
                current_user().id if current_user().role == 'sales'
                else customer.assigned_user_id
            ),
        )
        db.session.add(order)
        order.items.extend(items)
        db.session.flush()
        if not customer_created:
            previous_profile = customer_profile_snapshot(customer)
            profile_updates = {}
            if direct_customer_values:
                profile_updates.update({
                    'name': direct_customer_values['name'],
                    'phone': direct_customer_values['phone'],
                    'email': direct_customer_values['email'],
                })
            delivery_address = (request.form.get('delivery_address') or '').strip()
            if delivery_address:
                profile_updates['location'] = delivery_address
            changed_fields = []
            for field, value in profile_updates.items():
                if value and getattr(customer, field) != value:
                    setattr(customer, field, value)
                    changed_fields.append(field)
            if changed_fields:
                notify_customer_profile_update(customer, previous_profile)
                record_audit(
                    'customer.update',
                    'Customer',
                    customer.id,
                    {'source': 'order.create', 'fields': changed_fields},
                )
        snapshot_order_item_costs(order)
        record_audit('order.create', 'Order', order.id, {'customer_id': customer.id, 'total_amount': total_amount})
        db.session.commit()
        update_customer_points(customer.id)
        flash(f'Đã tạo đơn {order.code} cho {customer.name}.', 'success')
        return redirect(url_for('order_document', order_id=order.id))
    return render_template(
        'order_form.html',
        customer=customer,
        now=datetime.utcnow,
        source_order=None,
        discount_percentage=Decimal('0'),
        order_items=[None],
        order_company_profile=get_order_company_profile(active_organization_id()),
    )


@app.route('/orders/<int:order_id>/recreate')
def recreate_order(order_id):
    source_order = Order.query.join(Customer).filter(
        Order.id == order_id,
        Order.organization_id == active_organization_id(),
        Customer.id.in_(visible_customer_query().with_entities(Customer.id)),
    ).first_or_404()
    return render_template(
        'order_form.html',
        customer=source_order.customer,
        now=datetime.utcnow,
        source_order=source_order,
        discount_percentage=order_discount_percentage(
            source_order.items,
            source_order.discount_amount,
        ),
        order_items=source_order.items or [None],
        order_company_profile=get_order_company_profile(active_organization_id()),
    )


def get_visible_order(order_id):
    return Order.query.join(Customer).filter(
        Order.id == order_id,
        Order.organization_id == active_organization_id(),
        Customer.id.in_(visible_customer_query().with_entities(Customer.id)),
    ).first_or_404()


@app.route('/orders/<int:order_id>/edit', methods=['GET', 'POST'])
def edit_order(order_id):
    order = get_visible_order(order_id)
    if request.method == 'POST':
        status = (request.form.get('status') or '').strip()
        if status not in ORDER_STATUSES:
            flash('Trạng thái đơn hàng không hợp lệ.', 'danger')
            return redirect(url_for('edit_order', order_id=order.id))
        try:
            discount_percentage = parse_discount_percentage(
                request.form.get('discount_percentage'),
            )
            vat_amount = parse_vnd_amount(request.form.get('vat_amount'), 'VAT')
            deposit_amount = parse_vnd_amount(
                request.form.get('deposit_amount'), 'Tiền đặt cọc',
            )
            paid_amount = parse_vnd_amount(request.form.get('paid_amount'), 'Số tiền đã thu')
            items = parse_order_items(request.form)
            old_items = [
                (
                    item.product_code or '',
                    item.product_name,
                    item.unit or '',
                    item.quantity,
                    item.unit_price,
                )
                for item in order.items
            ]
            new_items = [
                (
                    item.product_code or '',
                    item.product_name,
                    item.unit or '',
                    item.quantity,
                    item.unit_price,
                )
                for item in items
            ]
            discount_amount = calculate_discount_amount(
                items,
                discount_percentage,
            )
            if (
                new_items == old_items
                and discount_percentage == order_discount_percentage(
                    order.items,
                    order.discount_amount,
                )
            ):
                discount_amount = order.discount_amount
            total_amount = calculate_order_total(
                items, discount_amount, vat_amount,
            )
            if deposit_amount > total_amount:
                raise ValueError('Tiền đặt cọc không được lớn hơn tổng tiền đơn.')
        except ValueError as error:
            flash(str(error), 'danger')
            return redirect(url_for('edit_order', order_id=order.id))

        note = (request.form.get('note') or '').strip()
        production_details_changed = old_items != new_items or (order.note or '') != note
        financial_details_changed = (
            old_items != new_items
            or order.discount_amount != discount_amount
            or order.vat_amount != vat_amount
            or order.deposit_amount != deposit_amount
        )
        paid_amount_changed = order.paid_amount != paid_amount
        pending_payment = (
            order.payment
            if order.payment and order.payment.status == 'pending'
            and (financial_details_changed or paid_amount_changed)
            else None
        )
        if (
            pending_payment
            and pending_payment.payment_method == 'payos'
            and pending_payment.checkout_url
        ):
            try:
                _payos_cancel_order_link(pending_payment)
            except RuntimeError as error:
                flash(f'Không thể sửa số tiền đơn: {error}', 'danger')
                return redirect(url_for('edit_order', order_id=order.id))

        order.items.clear()
        order.items.extend(items)
        order.discount_amount = discount_amount
        order.vat_amount = vat_amount
        order.total_amount = total_amount
        order.deposit_amount = deposit_amount
        previous_paid_amount = order.paid_amount or 0
        order.paid_amount = paid_amount
        order.status = status
        order.note = note
        order.delivery_address = (request.form.get('delivery_address') or '').strip()
        order.payment_details = (request.form.get('payment_details') or '').strip()
        if financial_details_changed:
            order.commission_override = None
            order.commission_override_reason = None
            order.commission_override_by = None
            order.commission_override_at = None
        if (
            order.payment
            and order.payment.status == 'pending'
            and (financial_details_changed or paid_amount_changed)
        ):
            order.payment.status = 'cancelled'
            record_audit('order.payment_cancelled', 'OrderPayment', order.payment.id, {
                'reason': 'order_financial_details_changed',
            })
        if production_details_changed and order.production_sent_at:
            order.production_sent_at = None
            if order.status == 'Đã gửi sản xuất':
                order.status = 'Đang xử lý'
        snapshot_order_item_costs(order, only_missing=False)
        record_audit('order.update', 'Order', order.id, {
            'total_amount': order.total_amount,
            'status': order.status,
        })
        add_payment_notification(order, previous_paid_amount, paid_amount)
        db.session.commit()
        update_customer_points(order.customer_id)
        flash(f'Đã cập nhật đơn {order.code}.', 'success')
        return redirect(url_for('order_document', order_id=order.id))
    return render_template(
        'order_edit.html',
        order=order,
        order_statuses=ORDER_STATUSES,
        discount_percentage=order_discount_percentage(
            order.items,
            order.discount_amount,
        ),
    )


@app.route('/orders/<int:order_id>/delete', methods=['POST'])
def delete_order(order_id):
    order = get_visible_order(order_id)
    if order.payment:
        flash('Không thể xóa đơn có lịch sử thanh toán; hãy giữ lại để đối soát.', 'warning')
        return redirect(url_for('order_document', order_id=order.id))
    order_code = order.code
    customer_id = order.customer_id
    record_audit('order.delete', 'Order', order.id, {'order_code': order_code})
    db.session.delete(order)
    db.session.commit()
    update_customer_points(customer_id)
    flash(f'Đã xóa đơn {order_code}.', 'success')
    return redirect(url_for('orders'))


@app.route('/orders/<int:order_id>/production', methods=['POST'])
def send_order_to_production(order_id):
    order = get_visible_order(order_id)
    order.production_sent_at = datetime.utcnow()
    order.status = 'Đã gửi sản xuất'
    production_message = production_order_message(order)
    record_audit('order.send_to_production', 'Order', order.id, {
        'item_count': len(order.items),
    })
    db.session.commit()
    return render_template(
        'production_order.html',
        order=order,
        production_message=production_message,
    )


def production_order_message(order):
    lines = [
        f'ĐƠN SẢN XUẤT: {order.code}',
        f'Trạng thái: {order.status}',
        '',
        'Sản phẩm:',
    ]
    lines.extend(
        f'- {item.product_code + " | " if item.product_code else ""}'
        f'{item.product_name} | ĐVT: {item.unit or "—"} | SL: {item.quantity:g}'
        for item in order.items
    )
    if order.note:
        lines.extend(['', f'Ghi chú sản xuất: {order.note}'])
    return '\n'.join(lines)


def _payos_checksum_key():
    return (
        os.environ.get('PAYOS_CHECKSUM_KEY', '').strip()
        or os.environ.get('PAYOS_WEBHOOK_SECRET', '').strip()
    )


def _payos_config():
    client_id = os.environ.get('PAYOS_CLIENT_ID', '').strip()
    api_key = os.environ.get('PAYOS_API_KEY', '').strip()
    checksum_key = _payos_checksum_key()
    if not client_id or not api_key or not checksum_key:
        raise RuntimeError(
            'Thiếu cấu hình PAYOS_CLIENT_ID, PAYOS_API_KEY hoặc PAYOS_WEBHOOK_SECRET.'
        )
    return client_id, api_key, checksum_key


def _payos_signature(data, secret):
    values = []
    for key in sorted(data):
        if key == 'signature':
            continue
        value = data[key]
        if isinstance(value, bool):
            value = str(value).lower()
        elif isinstance(value, (dict, list)):
            value = json.dumps(value, separators=(',', ':'), ensure_ascii=False)
        values.append(f'{key}={value if value is not None else ""}')
    return hmac.new(
        secret.encode('utf-8'),
        '&'.join(values).encode('utf-8'),
        hashlib.sha256,
    ).hexdigest()


def _new_payos_order_code():
    for _ in range(10):
        candidate = secrets.randbelow(900_000_000) + 100_000_000
        if not OrderPayment.query.filter_by(order_code=candidate).first():
            return candidate
    raise RuntimeError('Không tạo được mã giao dịch PayOS duy nhất.')


def _payos_create_order_link(payment):
    client_id, api_key, checksum_key = _payos_config()
    base_url = os.environ.get('PAYOS_API_URL', 'https://api-merchant.payos.vn').strip().rstrip('/')
    base_parts = urlsplit(base_url)
    if base_parts.scheme != 'https' or not base_parts.netloc:
        raise RuntimeError('PAYOS_API_URL phải là địa chỉ HTTPS hợp lệ.')

    payment_url = url_for(
        'customer_order_payment',
        token=payment.public_token,
        _external=True,
    )
    description = f'CRM {payment.order.code}'[:25]
    payload = {
        'orderCode': payment.order_code,
        'amount': payment.amount,
        'description': description,
        'cancelUrl': payment_url,
        'returnUrl': payment_url,
    }
    payload['signature'] = _payos_signature(payload, checksum_key)
    request_obj = Request(
        f'{base_url}/v2/payment-requests',
        data=json.dumps(payload).encode('utf-8'),
        headers={
            'Accept': 'application/json',
            'Content-Type': 'application/json',
            'User-Agent': 'CRM-HAY-PayOS/1.0',
            'x-client-id': client_id,
            'x-api-key': api_key,
        },
        method='POST',
    )
    try:
        with urlopen(request_obj, timeout=15) as response:
            result = json.loads(response.read().decode('utf-8'))
    except HTTPError as error:
        raise RuntimeError(f'PayOS từ chối yêu cầu thanh toán (HTTP {error.code}).') from error
    except (URLError, TimeoutError) as error:
        raise RuntimeError('Không thể kết nối PayOS. Vui lòng thử lại sau.') from error
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise RuntimeError('PayOS trả về phản hồi không hợp lệ.') from error

    if not isinstance(result, dict) or result.get('code') not in (None, '00'):
        raise RuntimeError('PayOS không tạo được yêu cầu thanh toán.')
    data = result.get('data')
    if not isinstance(data, dict) or not data.get('checkoutUrl') or not data.get('qrCode'):
        raise RuntimeError('PayOS không trả về đủ liên kết hoặc dữ liệu QR.')
    return data['checkoutUrl'], data['qrCode'], result


def _payos_cancel_order_link(payment):
    client_id, api_key, _ = _payos_config()
    base_url = os.environ.get('PAYOS_API_URL', 'https://api-merchant.payos.vn').strip().rstrip('/')
    base_parts = urlsplit(base_url)
    if base_parts.scheme != 'https' or not base_parts.netloc:
        raise RuntimeError('PAYOS_API_URL phải là địa chỉ HTTPS hợp lệ.')
    request_obj = Request(
        f'{base_url}/v2/payment-requests/{payment.order_code}/cancel',
        data=json.dumps({
            'cancellationReason': 'Đơn hàng đã thay đổi trong CRM',
        }).encode('utf-8'),
        headers={
            'Accept': 'application/json',
            'Content-Type': 'application/json',
            'User-Agent': 'CRM-HAY-PayOS/1.0',
            'x-client-id': client_id,
            'x-api-key': api_key,
        },
        method='POST',
    )
    try:
        with urlopen(request_obj, timeout=15) as response:
            result = json.loads(response.read().decode('utf-8'))
    except HTTPError as error:
        raise RuntimeError(f'PayOS từ chối hủy liên kết (HTTP {error.code}).') from error
    except (URLError, TimeoutError) as error:
        raise RuntimeError('Không thể xác nhận hủy liên kết PayOS. Vui lòng thử lại.') from error
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise RuntimeError('PayOS trả về phản hồi hủy liên kết không hợp lệ.') from error
    if (
        not isinstance(result, dict)
        or result.get('code') != '00'
        or not isinstance(result.get('data'), dict)
        or result['data'].get('status') != 'CANCELLED'
    ):
        raise RuntimeError(
            'PayOS chưa xác nhận hủy liên kết. Hãy kiểm tra trạng thái thanh toán rồi thử lại.'
        )


def _qr_data_uri(qr_value):
    import qrcode
    from qrcode.image.svg import SvgPathImage

    image = qrcode.make(qr_value, image_factory=SvgPathImage)
    svg_data = image.to_string()
    if isinstance(svg_data, str):
        svg_data = svg_data.encode('utf-8')
    return 'data:image/svg+xml;base64,' + base64.b64encode(svg_data).decode('ascii')


@app.route('/api/payos/webhook', methods=['GET', 'POST'])
@app.route('/api/payos/webhook/', methods=['GET', 'POST'])
def payos_webhook():
    if request.method == 'GET':
        return {'ok': True, 'service': 'payos-webhook'}

    payload = request.get_json(silent=True)
    if not isinstance(payload, dict) or not isinstance(payload.get('data'), dict):
        return {'ok': False, 'message': 'PayOS payload không hợp lệ.'}, 400
    data = payload['data']
    signature = payload.get('signature') or data.get('signature')
    checksum_key = _payos_checksum_key()
    if not checksum_key:
        return {'ok': False, 'message': 'PayOS checksum key chưa được cấu hình.'}, 503
    if not isinstance(signature, str) or not hmac.compare_digest(
        signature,
        _payos_signature(data, checksum_key),
    ):
        return {'ok': False, 'message': 'Chữ ký PayOS không hợp lệ.'}, 403

    raw_order_code = data.get('orderCode')
    if isinstance(raw_order_code, bool) or not str(raw_order_code or '').isdigit():
        return {'ok': False, 'message': 'Mã đơn PayOS không hợp lệ.'}, 400
    payment = OrderPayment.query.filter_by(order_code=int(raw_order_code)).first()
    if not payment:
        app.logger.warning(
            'Ignoring signed PayOS webhook for unknown orderCode %s',
            raw_order_code,
        )
        return {'code': '00', 'desc': 'ignored'}

    raw_amount = data.get('amount')
    if isinstance(raw_amount, bool) or not isinstance(raw_amount, int):
        return {'ok': False, 'message': 'Số tiền PayOS không hợp lệ.'}, 400
    if raw_amount != payment.amount:
        return {'ok': False, 'message': 'Số tiền thanh toán không khớp.'}, 400

    successful = (
        str(payload.get('code', data.get('code', '00'))) == '00'
        and payload.get('success', True) is not False
    )
    if not successful:
        return {'code': '00', 'desc': 'ignored'}
    if payment.status == 'paid':
        return {'code': '00', 'desc': 'already processed'}

    previous_paid_amount = payment.order.paid_amount or 0
    payment.status = 'paid'
    payment.paid_at = datetime.utcnow()
    payment.provider_payload = json.dumps(payload, ensure_ascii=False)
    payment.order.paid_amount = (payment.order.paid_amount or 0) + payment.amount
    add_payment_notification(
        payment.order,
        previous_paid_amount,
        payment.order.paid_amount,
    )
    record_audit(
        'order.payment_received',
        'OrderPayment',
        payment.id,
        {'amount': payment.amount, 'provider': 'payos'},
        payment.organization_id,
    )
    db.session.commit()
    return {'code': '00', 'desc': 'success'}


@app.route('/payment/order/<token>')
def customer_order_payment(token):
    payment = OrderPayment.query.filter_by(public_token=token).first_or_404()
    qr_image = (
        _qr_data_uri(payment.qr_code)
        if payment.status == 'pending' and payment.qr_code else None
    )
    return render_template('customer_payment.html', payment=payment, qr_image=qr_image)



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
        paid_amount = parse_vnd_amount(
            request.form.get('paid_amount'), 'Số tiền đã thu',
        )
    except ValueError as error:
        flash(str(error), 'danger')
        return redirect(url_for('commission_order_detail', order_id=order.id))
    if order.payment and order.payment.status == 'pending' and order.paid_amount != paid_amount:
        if order.payment.payment_method == 'payos' and order.payment.checkout_url:
            try:
                _payos_cancel_order_link(order.payment)
            except RuntimeError as error:
                flash(f'Không thể cập nhật số tiền đơn: {error}', 'danger')
                return redirect(url_for('commission_order_detail', order_id=order.id))
        order.payment.status = 'cancelled'
        record_audit('order.payment_cancelled', 'OrderPayment', order.payment.id, {
            'reason': 'manual_payment_updated',
        })
    previous_paid_amount = order.paid_amount or 0
    order.paid_amount = paid_amount
    add_payment_notification(order, previous_paid_amount, paid_amount)
    record_audit('order.payment_update', 'Order', order.id, {'paid_amount': paid_amount})
    db.session.commit()
    flash('Đã cập nhật số tiền khách đã thanh toán.', 'success')
    return redirect(url_for('commission_order_detail', order_id=order.id))


@app.route('/orders/<int:order_id>/payment/payos', methods=['POST'])
def create_order_payment(order_id):
    order = get_visible_order(order_id)
    try:
        payment = ensure_order_payos_payment(order)
    except RuntimeError as error:
        flash(str(error), 'danger')
        return redirect(url_for('order_document', order_id=order.id))
    if payment is None:
        flash('Đơn hàng không còn số dư cần thanh toán.', 'warning')
        return redirect(url_for('order_document', order_id=order.id))
    flash('Đã tạo mã QR và liên kết thanh toán PayOS.', 'success')
    return redirect(url_for('order_document', order_id=order.id))


def ensure_order_payos_payment(order):
    remaining_amount = int(round(max(
        (order.total_amount or 0) - (order.paid_amount or 0), 0,
    )))
    deposit_remaining = int(round(max(
        (order.deposit_amount or 0) - (order.paid_amount or 0), 0,
    )))
    if deposit_remaining > 0:
        amount = min(remaining_amount, deposit_remaining)
        installment = 'deposit'
    else:
        amount = remaining_amount
        installment = 'balance' if (order.deposit_amount or 0) > 0 else 'full'
    if amount <= 0:
        return None
    organization_id = order.organization_id or active_organization_id()
    if not organization_id:
        raise RuntimeError('Đơn hàng chưa thuộc workspace hợp lệ.')

    payment = order.payment
    if (
        payment
        and payment.payment_method == 'payos'
        and payment.status == 'pending'
        and payment.amount == amount
        and payment.installment == installment
        and payment.checkout_url
        and payment.qr_code
    ):
        return payment

    if (
        payment
        and payment.payment_method == 'payos'
        and payment.status == 'pending'
        and payment.checkout_url
    ):
        try:
            _payos_cancel_order_link(payment)
        except RuntimeError as error:
            raise RuntimeError(f'Không thể cập nhật khoản thanh toán: {error}') from error
        payment.status = 'cancelled'
        record_audit('order.payment_cancelled', 'OrderPayment', payment.id, {
            'reason': 'payment_amount_changed',
        })

    if payment is None:
        payment = OrderPayment(
            order=order,
            organization_id=organization_id,
            user_id=current_user().id,
            order_code=_new_payos_order_code(),
            public_token=secrets.token_urlsafe(32),
            amount=amount,
            payment_method='payos',
            status='pending',
            installment=installment,
        )
        db.session.add(payment)
    else:
        payment.organization_id = organization_id
        payment.user_id = current_user().id
        payment.order_code = _new_payos_order_code()
        payment.public_token = payment.public_token or secrets.token_urlsafe(32)
        payment.amount = amount
        payment.payment_method = 'payos'
        payment.status = 'pending'
        payment.installment = installment
        payment.checkout_url = None
        payment.qr_code = None
        payment.provider_payload = None
        payment.paid_at = None

    try:
        checkout_url, qr_code, provider_payload = _payos_create_order_link(payment)
    except RuntimeError as error:
        db.session.rollback()
        raise RuntimeError(f'Không thể tạo thanh toán PayOS: {error}') from error

    payment.checkout_url = checkout_url
    payment.qr_code = qr_code
    payment.provider_payload = json.dumps(provider_payload, ensure_ascii=False)
    db.session.flush()
    record_audit('order.payment_created', 'OrderPayment', payment.id, {
        'amount': amount,
        'provider': 'payos',
        'installment': installment,
    }, organization_id)
    db.session.commit()
    return payment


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
        commission_estimate=calculate_order_commission_amount(order),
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
    qr_image = (
        _qr_data_uri(order.payment.qr_code)
        if order.payment and order.payment.status == 'pending' and order.payment.qr_code else None
    )
    return render_template(
        'order_document.html',
        order=order,
        order_company_profile=get_order_company_profile(active_organization_id()),
        commission_summary=order_commission_summary(order),
        commission_estimate=calculate_order_commission_amount(order),
        is_commission_admin=current_user().role == 'admin',
        can_view_order_commission=(
            current_user().role == 'admin'
            or order.sales_user_id == current_user().id
        ),
        qr_image=qr_image,
        customer_payment_url=(
            url_for('customer_order_payment', token=order.payment.public_token, _external=True)
            if order.payment and order.payment.public_token else None
        ),
    )


@app.route('/orders/<int:order_id>/delivery-slip')
def order_delivery_slip(order_id):
    order = get_visible_order(order_id)
    remaining_amount = int(round(max(
        (order.total_amount or 0) - (order.paid_amount or 0), 0,
    )))
    qr_image = None
    payment_error = None
    if remaining_amount > 0:
        try:
            payment = ensure_order_payos_payment(order)
            if payment and payment.status == 'pending' and payment.qr_code:
                qr_image = _qr_data_uri(payment.qr_code)
        except RuntimeError as error:
            payment_error = str(error)
    return render_template(
        'order_delivery_slip.html',
        order=order,
        order_company_profile=get_order_company_profile(active_organization_id()),
        remaining_amount=remaining_amount,
        qr_image=qr_image,
        payment_error=payment_error,
    )


@app.route('/orders/<int:order_id>/commission-cost-image', methods=['POST'])
def upload_order_commission_cost_image(order_id):
    order = get_visible_order(order_id)
    if current_user().role != 'admin' and order.sales_user_id != current_user().id:
        return 'Không tìm thấy đơn hàng.', 404

    serializer = URLSafeTimedSerializer(
        app.config['SECRET_KEY'],
        salt='commission-cost-review',
    )

    def load_review_token(expected_stage):
        try:
            review_data = serializer.loads(
                request.form.get('review_token') or '',
                max_age=1800,
            )
        except BadSignature:
            return None
        if (
            not isinstance(review_data, dict)
            or review_data.get('stage') != expected_stage
            or review_data.get('order_id') != order.id
            or review_data.get('organization_id') != order.organization_id
            or review_data.get('user_id') != current_user().id
            or review_data.get('items_fingerprint') != commission_order_items_fingerprint(order)
        ):
            return None
        return review_data

    if request.form.get('apply_costs') == '1':
        review = load_review_token('apply')
        costs = review.get('costs') if review else None
        cost_units = review.get('cost_units') if review else None
        expected_item_ids = {str(item.id) for item in order.items}
        if (
            not isinstance(costs, dict)
            or set(costs) != expected_item_ids
            or not isinstance(cost_units, dict)
            or set(cost_units) != expected_item_ids
        ):
            flash('Kết quả đối chiếu đã hết hạn hoặc không hợp lệ. Hãy tải ảnh lên lại.', 'warning')
            return redirect(url_for('order_document', order_id=order.id))

        updates = []
        for item in order.items:
            try:
                cost_price = float(costs[str(item.id)])
            except (TypeError, ValueError):
                flash('Có giá vốn không hợp lệ. Hãy tải ảnh lên lại.', 'danger')
                return redirect(url_for('order_document', order_id=order.id))
            if (
                not math.isfinite(cost_price)
                or cost_price < 0
                or not isinstance(cost_units[str(item.id)], str)
                or normalize_commission_unit(cost_units[str(item.id)])
                != normalize_commission_unit(item.unit or '')
            ):
                flash('Đơn vị hoặc giá vốn đã thay đổi. Hãy tải ảnh lên lại.', 'danger')
                return redirect(url_for('order_document', order_id=order.id))
            updates.append((item, cost_price))

        if not updates:
            flash('Đơn hàng chưa có dòng sản phẩm để cập nhật.', 'warning')
            return redirect(url_for('order_document', order_id=order.id))
        for item, cost_price in updates:
            item.cost_price_snapshot = cost_price
        record_audit(
            'commission.cost_image_apply',
            'Order',
            order.id,
            {'updated_items': len(updates), 'source': 'ocr_review_and_manual_input'},
        )
        db.session.commit()
        flash(
            f'Đã cập nhật giá vốn cho {len(updates)} dòng hàng. '
            'Hoa hồng được tính lại theo giá vốn mới.',
            'success',
        )
        return redirect(url_for('order_document', order_id=order.id))

    selection_token = None
    cost_rows = None
    if request.form.get('preview_costs') == '1':
        review = load_review_token('select')
        cost_rows = review.get('cost_rows') if review else None
        if (
            not isinstance(cost_rows, list)
            or not cost_rows
            or any(
                not isinstance(row, dict)
                or not isinstance(row.get('product_name'), str)
                or not isinstance(row.get('unit'), str)
                or not isinstance(row.get('cost_price'), (int, float))
                or not math.isfinite(row['cost_price'])
                or row['cost_price'] < 0
                for row in cost_rows
            )
        ):
            flash('Kết quả đối chiếu đã hết hạn hoặc không hợp lệ. Hãy tải ảnh lên lại.', 'warning')
            return redirect(url_for('order_document', order_id=order.id))
        selection_token = request.form.get('review_token')
        discount_amount = review.get('discount_amount', 0)
        vat_label = review.get('vat_label', '')
        matches = match_commission_cost_rows(order.items, cost_rows)
        form_values = {}
        selected_costs = {}
        selected_units = {}
        selected_indexes = {}
        errors = {}
        for item in order.items:
            item_key = str(item.id)
            selected_index = (request.form.get(f'cost_row_{item_key}') or '').strip()
            manual_value = (request.form.get(f'manual_cost_{item_key}') or '').strip()
            form_values[item.id] = {
                'selected_row_index': selected_index,
                'manual_cost': manual_value,
            }
            chosen_row = None
            if selected_index:
                try:
                    row_index = int(selected_index)
                    if row_index < 0 or row_index >= len(cost_rows):
                        raise ValueError
                    chosen_row = cost_rows[row_index]
                    selected_indexes.setdefault(row_index, []).append(item.id)
                except ValueError:
                    errors[item.id] = 'Dòng ảnh đã chọn không hợp lệ.'
                    continue

            if manual_value:
                if not normalize_commission_unit(item.unit or ''):
                    errors[item.id] = 'Sản phẩm trong đơn chưa có ĐVT để nhập giá vốn.'
                    continue
                try:
                    selected_costs[item.id] = parse_vnd_amount(
                        manual_value,
                        f'Giá vốn của {item.product_name}',
                    )
                except ValueError as error:
                    errors[item.id] = str(error)
                    continue
                selected_units[item.id] = item.unit or ''
            elif chosen_row is None:
                errors[item.id] = 'Chọn một dòng từ ảnh hoặc nhập giá vốn theo ĐVT của đơn.'
            else:
                selected_costs[item.id] = chosen_row['cost_price']
                selected_units[item.id] = item.unit or ''

        for row_item_ids in selected_indexes.values():
            if len(row_item_ids) > 1:
                for item_id in row_item_ids:
                    errors[item_id] = (
                        'Một dòng ảnh không thể dùng cho nhiều sản phẩm trong đơn. '
                        'Hãy bỏ chọn dòng ảnh ở sản phẩm bị trùng hoặc chọn dòng khác.'
                    )

        item_reviews = []
        for item in order.items:
            matched_row = matches.get(item.id)
            form_value = form_values[item.id]
            row_index = None
            if form_value['selected_row_index']:
                try:
                    row_index = int(form_value['selected_row_index'])
                except ValueError:
                    pass
            selected_row = (
                cost_rows[row_index]
                if row_index is not None and 0 <= row_index < len(cost_rows)
                else None
            )
            item_reviews.append({
                'item': item,
                'matched_row': matched_row,
                'selected_row': selected_row,
                'selected_row_index': form_value['selected_row_index'],
                'manual_cost': form_value['manual_cost'],
                'resolved_cost': selected_costs.get(item.id),
                'unit_match': bool(
                    selected_row
                    and normalize_commission_unit(item.unit or '')
                    and normalize_commission_unit(item.unit or '')
                    == normalize_commission_unit(selected_row.get('unit') or '')
                ),
                'suggestion_indexes': suggest_commission_cost_row_indexes(item, cost_rows),
                'option_unit_matches': [
                    bool(
                        normalize_commission_unit(item.unit or '')
                        and normalize_commission_unit(item.unit or '')
                        == normalize_commission_unit(row.get('unit') or '')
                    )
                    for row in cost_rows
                ],
                'error': errors.get(item.id),
            })

        if errors:
            matched_costs = {
                item.id: row['cost_price']
                for item in order.items
                if (row := matches.get(item.id))
            }
            matched_units = {
                item.id: row['unit']
                for item in order.items
                if (row := matches.get(item.id))
            }
            commission_breakdown = calculate_order_commission_breakdown(
                order,
                cost_price_overrides=matched_costs,
                cost_price_units=matched_units,
            )
            return render_template(
                'commission_cost_review.html',
                order=order,
                item_reviews=item_reviews,
                commission_breakdown=commission_breakdown,
                review_stage='select',
                review_token=selection_token,
                cost_rows=cost_rows,
                discount_amount=discount_amount,
                vat_label=vat_label,
                form_error='Hãy sửa các dòng được đánh dấu trước khi xem trước.',
            )

        cost_overrides = {
            item.id: selected_costs[item.id]
            for item in order.items
        }
        cost_units = {
            item.id: selected_units[item.id]
            for item in order.items
        }
        commission_breakdown = calculate_order_commission_breakdown(
            order,
            cost_price_overrides=cost_overrides,
            cost_price_units=cost_units,
        )
        apply_token = serializer.dumps({
            'stage': 'apply',
            'order_id': order.id,
            'organization_id': order.organization_id,
            'user_id': current_user().id,
            'items_fingerprint': commission_order_items_fingerprint(order),
            'costs': {
                str(item_id): float(cost)
                for item_id, cost in selected_costs.items()
            },
            'cost_units': {
                str(item_id): unit
                for item_id, unit in selected_units.items()
            },
        })
        for review_item in item_reviews:
            review_item['resolved_cost'] = selected_costs[review_item['item'].id]
            review_item['resolved_unit'] = selected_units[review_item['item'].id]
            review_item['error'] = None
        return render_template(
            'commission_cost_review.html',
            order=order,
            item_reviews=item_reviews,
            commission_breakdown=commission_breakdown,
            review_stage='confirm',
            review_token=apply_token,
            cost_rows=cost_rows,
            discount_amount=discount_amount,
            vat_label=vat_label,
            form_error=None,
        )

    image_file = request.files.get('cost_image')
    if image_file is None:
        flash('Hãy chọn ảnh đơn giá vốn cần đọc.', 'danger')
        return redirect(url_for('order_document', order_id=order.id))
    try:
        ocr_result = read_commission_cost_image(image_file)
    except ValueError as error:
        flash(str(error), 'danger')
        return redirect(url_for('order_document', order_id=order.id))
    except (tesseract_runtime.TesseractNotFoundError, tesseract_runtime.TesseractError):
        logger.exception('Local OCR failed for order %s', order.id)
        flash(
            'Không đọc được ảnh. Hãy kiểm tra Tesseract OCR và bộ ngôn ngữ tiếng Việt đã được cài đặt.',
            'danger',
        )
        return redirect(url_for('order_document', order_id=order.id))

    matches = match_commission_cost_rows(order.items, ocr_result['rows'])
    matched_costs = {
        item.id: matches[item.id]['cost_price']
        for item in order.items if matches.get(item.id)
    }
    matched_cost_units = {
        item.id: matches[item.id]['unit']
        for item in order.items if matches.get(item.id)
    }
    commission_breakdown = calculate_order_commission_breakdown(
        order,
        cost_price_overrides=matched_costs,
        cost_price_units=matched_cost_units,
    )
    item_reviews = []
    for item in order.items:
        matched_row = matches.get(item.id)
        matched_row_index = next(
            (
                row_index for row_index, row in enumerate(ocr_result['rows'])
                if row is matched_row
            ),
            None,
        )
        item_reviews.append({
            'item': item,
            'matched_row': matched_row,
            'selected_row': matched_row,
            'selected_row_index': (
                '' if matched_row_index is None else str(matched_row_index)
            ),
            'manual_cost': '',
            'resolved_cost': (
                matched_row['cost_price'] if matched_row else None
            ),
            'unit_match': bool(
                matched_row
                and normalize_commission_unit(item.unit or '')
                and normalize_commission_unit(matched_row['unit'] or '')
                and normalize_commission_unit(item.unit or '')
                == normalize_commission_unit(matched_row['unit'] or '')
            ),
            'suggestion_indexes': suggest_commission_cost_row_indexes(
                item,
                ocr_result['rows'],
            ),
            'option_unit_matches': [
                bool(
                    normalize_commission_unit(item.unit or '')
                    and normalize_commission_unit(item.unit or '')
                    == normalize_commission_unit(row.get('unit') or '')
                )
                for row in ocr_result['rows']
            ],
            'error': None,
        })
    review_token = serializer.dumps({
        'stage': 'select',
        'order_id': order.id,
        'organization_id': order.organization_id,
        'user_id': current_user().id,
        'items_fingerprint': commission_order_items_fingerprint(order),
        'cost_rows': ocr_result['rows'],
        'discount_amount': ocr_result['discount_amount'],
        'vat_label': ocr_result['vat_label'],
    })
    return render_template(
        'commission_cost_review.html',
        order=order,
        item_reviews=item_reviews,
        commission_breakdown=commission_breakdown,
        review_stage='select',
        review_token=review_token,
        cost_rows=ocr_result['rows'],
        discount_amount=ocr_result['discount_amount'],
        vat_label=ocr_result['vat_label'],
        form_error=None,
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
    return send_file(
        build_order_pdf(
            order,
            get_order_company_profile(active_organization_id()),
        ),
        mimetype='application/pdf',
        as_attachment=True,
        download_name=f'don-dat-hang-{order.code}.pdf',
    )


@app.route('/customers/<int:c_id>/edit', methods=['GET', 'POST'])
def edit_customer(c_id):
    c = get_visible_customer(c_id)
    if request.method == 'POST':
        previous_profile = customer_profile_snapshot(c, include_notes=True)
        c.name = request.form.get('name')
        c.facebook_id = request.form.get('facebook_id')
        c.email = request.form.get('email')
        c.phone = sanitize_customer_phone(request.form.get('phone'))
        c.notes = request.form.get('notes')
        c.location = request.form.get('location')
        c.tags = request.form.get('tags')
        record_audit('customer.update', 'Customer', c.id)
        notify_customer_profile_update(c, previous_profile, include_notes=True)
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
    organization_id = active_organization_id()
    items = Setting.query.filter_by(
        organization_id=organization_id,
    ).filter(
        ~Setting.key.like('ORDER_COMPANY_%'),
        Setting.key != HANOI_SALES_ROTATION_SETTING_KEY,
    ).order_by(Setting.key).all()
    facebook_secret_setting_ids = {
        item.id for item in items
        if item.key.startswith('FACEBOOK_') and any(
            secret_name in item.key
            for secret_name in ('TOKEN', 'SECRET', 'VERIFY')
        )
    }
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
        facebook_secret_setting_ids=facebook_secret_setting_ids,
        order_company_profile=get_order_company_profile(organization_id),
    )


@app.route('/settings/order-company', methods=['POST'])
@admin_required
def save_order_company_settings():
    organization_id = active_organization_id()
    profile_values = {
        'company_name': (request.form.get('company_name') or '').strip(),
        'company_bank_account': (request.form.get('company_bank_account') or '').strip(),
        'company_phone': (request.form.get('company_phone') or '').strip(),
        'company_tax_id': (request.form.get('company_tax_id') or '').strip(),
    }
    address_labels = request.form.getlist('address_label')
    address_values = request.form.getlist('address_value')
    if len(address_labels) != len(address_values):
        flash('Danh sách địa chỉ không hợp lệ.', 'danger')
        return redirect(url_for('settings'))

    company_addresses = []
    for label, address in zip(address_labels, address_values):
        label = label.strip()
        address = address.strip()
        if not address:
            continue
        if len(label) > 80 or len(address) > 300:
            flash('Nhãn hoặc địa chỉ công ty vượt quá độ dài cho phép.', 'danger')
            return redirect(url_for('settings'))
        company_addresses.append({
            'label': label or f'Địa chỉ {len(company_addresses) + 1}',
            'address': address,
        })

    if not profile_values['company_name'] or not company_addresses:
        flash('Tên công ty và ít nhất một địa chỉ là bắt buộc.', 'danger')
        return redirect(url_for('settings'))

    maximum_lengths = {
        'company_name': 150,
        'company_bank_account': 120,
        'company_phone': 50,
        'company_tax_id': 50,
    }
    if any(
        len(value) > maximum_lengths[field]
        for field, value in profile_values.items()
    ):
        flash('Một hoặc nhiều thông tin công ty vượt quá độ dài cho phép.', 'danger')
        return redirect(url_for('settings'))

    for field, key in ORDER_COMPANY_SETTING_KEYS.items():
        setting = Setting.query.filter_by(
            organization_id=organization_id,
            key=key,
        ).first()
        if setting:
            setting.value = profile_values[field]
        else:
            db.session.add(Setting(
                organization_id=organization_id,
                key=key,
                value=profile_values[field],
                description=f'Thông tin công ty trên đơn hàng: {field}',
            ))

    serialized_addresses = json.dumps(company_addresses, ensure_ascii=False)
    addresses_setting = Setting.query.filter_by(
        organization_id=organization_id,
        key=ORDER_COMPANY_ADDRESSES_SETTING_KEY,
    ).first()
    if addresses_setting:
        addresses_setting.value = serialized_addresses
    else:
        db.session.add(Setting(
            organization_id=organization_id,
            key=ORDER_COMPANY_ADDRESSES_SETTING_KEY,
            value=serialized_addresses,
            description='Các địa chỉ công ty trên đơn hàng',
        ))

    legacy_address = Setting.query.filter_by(
        organization_id=organization_id,
        key=ORDER_COMPANY_LEGACY_ADDRESS_SETTING_KEY,
    ).first()
    if legacy_address:
        legacy_address.value = company_addresses[0]['address']
    else:
        db.session.add(Setting(
            organization_id=organization_id,
            key=ORDER_COMPANY_LEGACY_ADDRESS_SETTING_KEY,
            value=company_addresses[0]['address'],
            description='Địa chỉ công ty tương thích bản cũ',
        ))
    record_audit(
        'order.company_profile_update',
        'Setting',
        details={'organization_id': organization_id},
    )
    db.session.commit()
    flash('Đã lưu thông tin công ty trên đơn hàng.', 'success')
    return redirect(url_for('settings'))


@app.route('/messages/monitor')
@admin_required
def facebook_messenger_monitor():
    return render_template('facebook_messenger_monitor.html')


@app.route('/api/messages/monitor/status')
@admin_required
def facebook_messenger_monitor_status():
    organization_id = active_organization_id()
    pages = FacebookInboxPage.query.filter_by(
        organization_id=organization_id,
    ).order_by(FacebookInboxPage.page_name).all()
    conversations = FacebookInboxConversation.query.filter_by(
        organization_id=organization_id,
    )
    messages = FacebookInboxMessage.query.filter_by(
        organization_id=organization_id,
    )
    # Only report jobs created by the Messenger inbox sync flow.
    # The broader Facebook customer-import job also writes "Page x/y: ..."
    # progress and must not be mistaken for an inbox sync.
    inbox_job = SyncJob.query.filter(
        SyncJob.organization_id == organization_id,
        SyncJob.message.like('Đồng bộ hộp thư Messenger:%'),
    ).order_by(SyncJob.created_at.desc()).first()
    last_webhook = Setting.query.filter_by(
        organization_id=organization_id,
        key='FACEBOOK_LAST_WEBHOOK_AT',
    ).first()
    last_inbox_sync = Setting.query.filter_by(
        organization_id=organization_id,
        key='FACEBOOK_LAST_INBOX_SYNC_AT',
    ).first()
    return {
        'token_configured': bool(get_facebook_token()),
        'app_secret_configured': bool(get_organization_setting_value(
            'FACEBOOK_APP_SECRET', organization_id,
        )),
        'verify_token_configured': bool(get_organization_setting_value(
            'FACEBOOK_WEBHOOK_VERIFY_TOKEN', organization_id,
        )),
        'page_count': len(pages),
        'pages': [{
            'id': page.page_id,
            'name': page.page_name,
            'updated_at': page.updated_at.isoformat() if page.updated_at else None,
        } for page in pages],
        'conversation_count': conversations.count(),
        'message_count': messages.count(),
        'unread_count': conversations.filter_by(is_unread=True).count(),
        'last_webhook_at': last_webhook.value if last_webhook else None,
        'last_inbox_sync_at': last_inbox_sync.value if last_inbox_sync else None,
        'sync_job': ({
            'status': inbox_job.status,
            'message': inbox_job.message or '',
            'imported': inbox_job.imported or 0,
            'created_at': inbox_job.created_at.isoformat() if inbox_job.created_at else None,
            'started_at': inbox_job.started_at.isoformat() if inbox_job.started_at else None,
            'finished_at': inbox_job.finished_at.isoformat() if inbox_job.finished_at else None,
        } if inbox_job else None),
        'checked_at': datetime.utcnow().isoformat(),
    }


def _normalized_marketing_text(value):
    decomposed = unicodedata.normalize('NFKD', str(value or '').casefold())
    plain = ''.join(char for char in decomposed if not unicodedata.combining(char))
    return re.sub(r'[^a-z0-9]+', ' ', plain).strip()


def generate_marketing_copy_with_local_ai(topic, page_names):
    """Generate a Vietnamese draft with a local Ollama-compatible endpoint only."""
    endpoint = os.environ.get(
        'CRM_MARKETING_AI_URL',
        'http://127.0.0.1:11434/api/generate',
    ).strip()
    parts = urlsplit(endpoint)
    if (
        parts.scheme != 'http'
        or parts.hostname not in {'127.0.0.1', 'localhost', '::1'}
        or parts.port != 11434
        or parts.path != '/api/generate'
    ):
        raise RuntimeError(
            'CRM_MARKETING_AI_URL phải trỏ đến Ollama cục bộ tại cổng 11434.'
        )
    model = os.environ.get('CRM_MARKETING_AI_MODEL', 'qwen2.5:3b').strip()
    if not model or len(model) > 120:
        raise RuntimeError('CRM_MARKETING_AI_MODEL không hợp lệ.')
    prompt = (
        'Bạn là biên tập viên marketing ngành sơn trang trí tại Việt Nam. '
        'Viết một bản nháp Facebook bằng tiếng Việt cho thương hiệu IHATA/Rosarock. '
        'Chủ đề: ' + topic + '. Fanpage mục tiêu: ' + ', '.join(page_names) + '. '
        'Tạo tiêu đề ngắn và nội dung có mở bài, thông tin hữu ích, lời kêu gọi hành động, '
        'hashtag phù hợp. Không tự bịa giá, khuyến mãi, bảo hành, chứng nhận, thông số '
        'kỹ thuật hoặc cam kết chất lượng; nếu thiếu dữ liệu thì không đề cập. '
        'Không khẳng định đã thi công một công trình cụ thể nếu không có dữ liệu. '
        'Chỉ trả về JSON hợp lệ với hai khóa title và body, không thêm markdown.'
    )
    payload = json.dumps({
        'model': model, 'prompt': prompt, 'stream': False,
        'format': 'json', 'options': {'temperature': 0.5},
    }).encode('utf-8')
    req = Request(
        endpoint, data=payload,
        headers={'Content-Type': 'application/json', 'Accept': 'application/json'},
        method='POST',
    )
    try:
        with urlopen(req, timeout=60) as response:
            result = json.loads(response.read().decode('utf-8'))
        generated = json.loads(result.get('response') or '{}')
    except (HTTPError, URLError, TimeoutError, UnicodeDecodeError, json.JSONDecodeError) as error:
        logger.warning('Local marketing AI generation failed: %s', type(error).__name__)
        raise RuntimeError(
            'Không kết nối được AI cục bộ. Kiểm tra Ollama và model đã cài trên máy chủ.'
        ) from error
    title = str(generated.get('title') or '').strip()[:240]
    body = str(generated.get('body') or '').strip()[:12000]
    if not title or not body:
        raise RuntimeError('AI trả về nội dung chưa đầy đủ. Vui lòng thử lại.')
    return title, body


@app.route('/marketing/creative/status')
@admin_required
def ai_marketing_creative_status():
    """Report local ComfyUI availability without contacting any paid API."""
    return jsonify(get_creative_engine_status())


@app.route('/marketing/creative/history')
@admin_required
def ai_marketing_creative_history():
    prompt_id = (request.args.get('prompt_id') or '').strip()
    try:
        history = get_creative_job_history(prompt_id)
        outputs = list_creative_outputs(prompt_id)
    except ValueError as error:
        return jsonify({'ok': False, 'message': str(error)}), 400
    except RuntimeError as error:
        return jsonify({'ok': False, 'message': str(error)}), 503
    return jsonify({'ok': True, 'prompt_id': prompt_id, 'history': history, 'outputs': outputs})


@app.route('/marketing/video/build', methods=['POST'])
@admin_required
def ai_marketing_video_build():
    raw_media = request.form.get('selected_media') or '[]'
    try:
        selected_media = json.loads(raw_media)
        result = build_slideshow(
            selected_media,
            configured_media_roots(),
            aspect=(request.form.get('aspect') or 'square').strip(),
            seconds_per_scene=request.form.get('seconds_per_scene') or '4',
        )
    except (TypeError, ValueError, json.JSONDecodeError, RuntimeError, OSError) as error:
        flash(f'Chưa dựng được video: {error}', 'warning')
        return redirect(url_for('ai_marketing'))
    record_audit(
        'marketing.video_slideshow_built', 'MarketingMedia', None,
        {'relative_path': result['relative_path'],
         'scene_count': result['scene_count'],
         'duration_seconds': result['duration_seconds'],
         'resolution': result['resolution']},
        organization_id=active_organization_id(),
    )
    db.session.commit()
    flash(
        f"Đã dựng video {result['resolution']} · {result['duration_seconds']} giây: "
        f"{result['relative_path']}. Video chưa được duyệt hoặc xuất bản.",
        'success',
    )
    return redirect(url_for('ai_marketing'))


@app.route('/marketing/creative/import', methods=['POST'])
@admin_required
def ai_marketing_creative_import():
    prompt_id = (request.form.get('prompt_id') or '').strip()
    raw_output = request.form.get('output_json') or ''
    try:
        output = json.loads(raw_output)
        saved = save_output_to_media_root(
            prompt_id, output, configured_media_roots(),
        )
    except (TypeError, ValueError, json.JSONDecodeError, RuntimeError, OSError) as error:
        flash(f'Chưa nhập được media vào thư viện: {error}', 'warning')
        return redirect(url_for('ai_marketing'))
    record_audit(
        'marketing.creative_output_imported', 'MarketingMedia', None,
        {'prompt_id': prompt_id, 'relative_path': saved['relative_path'],
         'size_bytes': saved['size_bytes']},
        organization_id=active_organization_id(),
    )
    db.session.commit()
    if request.accept_mimetypes.best == 'application/json':
        return jsonify({
            'ok': True,
            'filename': saved['filename'],
            'relative_path': saved['relative_path'],
            'size_bytes': saved['size_bytes'],
        })
    flash(
        f"Đã lưu {saved['relative_path']} vào thư viện media. "
        'Tệp vẫn cần được kiểm tra trước khi đưa vào bài đăng.',
        'success',
    )
    return redirect(url_for('ai_marketing'))


# Windows AI Agent API. These endpoints are public at the Flask auth layer but
# require a per-organization bearer token and accept only fixed image jobs.
def _creative_agent_org_from_token():
    auth = request.headers.get('Authorization', '')
    if not auth.startswith('Bearer '):
        return None
    supplied = hashlib.sha256(auth[7:].encode('utf-8')).hexdigest()
    if len(auth) < 20:
        return None
    credential = Setting.query.filter_by(key='creative_agent_token_sha256').all()
    for item in credential:
        if item.organization_id and secrets.compare_digest(item.value or '', supplied):
            return item.organization_id
    return None


@app.route('/marketing/creative/agent/enroll', methods=['POST'])
@admin_required
def marketing_creative_agent_enroll():
    organization_id = active_organization_id()
    if not organization_id:
        return jsonify({'ok': False, 'message': 'Không xác định được tổ chức.'}), 400
    token = secrets.token_urlsafe(48)
    digest = hashlib.sha256(token.encode('utf-8')).hexdigest()
    setting = Setting.query.filter_by(
        organization_id=organization_id, key='creative_agent_token_sha256',
    ).first()
    if setting:
        setting.value = digest
    else:
        db.session.add(Setting(
            organization_id=organization_id,
            key='creative_agent_token_sha256',
            value=digest,
            description='Hash khóa xác thực Windows AI Agent',
        ))
    record_audit('marketing.creative_agent_enrolled', 'CreativeAgent', None,
                 {'credential_rotated': True}, organization_id=organization_id)
    db.session.commit()
    return jsonify({
        'ok': True, 'token': token,
        'message': 'Sao chép khóa ngay và lưu trong tệp .env trên máy Windows. Khóa cũ đã bị thu hồi.',
    })


@app.route('/marketing/creative/agent/jobs', methods=['POST'])
@admin_required
def marketing_creative_agent_queue():
    payload = request.get_json(silent=True) or {}
    try:
        draft_id = int(payload.get('draft_id') or 0)
        size = int(payload.get('size') or 512)
        steps = int(payload.get('steps') or 20)
    except (TypeError, ValueError):
        return jsonify({'ok': False, 'message': 'Thông số không hợp lệ.'}), 400
    brand = str(payload.get('brand') or 'IHATA').strip().upper()
    if brand not in {'IHATA', 'ROSAROCK'} or size not in {512, 640} or steps not in {15, 20, 25}:
        return jsonify({'ok': False, 'message': 'Thương hiệu hoặc cấu hình ảnh không hợp lệ.'}), 400
    draft = MarketingContentDraft.query.filter_by(
        id=draft_id, organization_id=active_organization_id(), status='pending_review',
    ).first()
    if not draft:
        return jsonify({'ok': False, 'message': 'Không tìm thấy bản nháp đang chờ kiểm duyệt.'}), 404
    # Use the first verified image already attached to the draft as an optional
    # visual reference. The agent receives it only through the authenticated API.
    reference_root_index = None
    reference_relative_path = None
    try:
        manifest = json.loads(draft.media_manifest or '[]')
        for item in manifest if isinstance(manifest, list) else []:
            if not isinstance(item, dict) or item.get('media_type') != 'image':
                continue
            root_index = int(item.get('root_index', -1))
            relative = Path(str(item.get('relative_path') or ''))
            roots = configured_media_roots()
            if root_index < 0 or root_index >= len(roots) or relative.is_absolute() or not relative.parts:
                continue
            root = Path(roots[root_index]).resolve(strict=True)
            candidate = (root / relative).resolve(strict=True)
            candidate.relative_to(root)
            if candidate.is_file() and not candidate.is_symlink() and candidate.suffix.lower() in {'.png', '.jpg', '.jpeg', '.webp'}:
                reference_root_index = root_index
                reference_relative_path = relative.as_posix()
                break
    except (TypeError, ValueError, OSError, RuntimeError, json.JSONDecodeError):
        reference_root_index = None
        reference_relative_path = None
    job = CreativeAgentJob(
        organization_id=active_organization_id(), draft_id=draft.id,
        brand=brand, size=size, steps=steps,
        reference_root_index=reference_root_index,
        reference_relative_path=reference_relative_path,
        status='queued',
    )
    db.session.add(job)
    record_audit('marketing.creative_agent_job_queued', 'CreativeAgentJob', job.id,
                 {'draft_id': draft.id, 'brand': brand}, organization_id=active_organization_id())
    db.session.commit()
    return jsonify({'ok': True, 'job_id': job.id, 'status': job.status})


@app.route('/marketing/creative/agent/status', methods=['GET'])
@admin_required
def marketing_creative_agent_status():
    jobs = CreativeAgentJob.query.filter_by(
        organization_id=active_organization_id(),
    ).order_by(CreativeAgentJob.created_at.desc()).limit(15).all()
    return jsonify({'ok': True, 'jobs': [{
        'id': job.id, 'draft_id': job.draft_id, 'brand': job.brand,
        'status': job.status, 'result_path': job.result_path,
        'preview_url': url_for('marketing_creative_agent_preview', job_id=job.id) if job.status == 'completed' and job.result_path else None,
        'video_path': job.video_path,
        'video_url': url_for('marketing_creative_agent_video', job_id=job.id) if job.video_path else None,
        'error_message': job.error_message,
        'created_at': job.created_at.strftime('%d/%m/%Y %H:%M') if job.created_at else '',
    } for job in jobs]})


@app.route('/api/creative-agent/next', methods=['GET'])
def api_creative_agent_next():
    organization_id = _creative_agent_org_from_token()
    if not organization_id:
        return jsonify({'ok': False, 'message': 'Xác thực Agent thất bại.'}), 401
    job = CreativeAgentJob.query.filter_by(
        organization_id=organization_id, status='queued',
    ).order_by(CreativeAgentJob.created_at.asc()).with_for_update().first()
    if not job:
        return jsonify({'ok': True, 'job': None})
    draft = MarketingContentDraft.query.filter_by(
        id=job.draft_id, organization_id=organization_id, status='pending_review',
    ).first()
    if not draft:
        draft = MarketingContentDraft.query.filter_by(
            id=job.draft_id, organization_id=organization_id, status='approved',
        ).first()
    if not draft:
        job.status = 'failed'
        job.error_message = 'Bản nháp không còn ở trạng thái chờ kiểm duyệt.'
        job.finished_at = datetime.utcnow()
        db.session.commit()
        return jsonify({'ok': True, 'job': None})
    job.status = 'running'
    job.started_at = datetime.utcnow()
    db.session.commit()
    return jsonify({'ok': True, 'job': {
        'id': job.id, 'brand': job.brand, 'size': job.size, 'steps': job.steps,
        'title': draft.title, 'topic': draft.topic, 'body': draft.body[:1800],
        'has_reference_image': bool(job.reference_relative_path),
    }})


@app.route('/marketing/creative/agent/jobs/<job_id>/video', methods=['GET'])
@admin_required
def marketing_creative_agent_video(job_id):
    """Serve only the generated MP4 belonging to this organization."""
    job = CreativeAgentJob.query.filter_by(
        id=job_id, organization_id=active_organization_id(),
    ).first_or_404()
    relative = Path(job.video_path or '')
    if relative.is_absolute() or not relative.parts or any(part in {'', '.', '..'} for part in relative.parts):
        abort(404)
    roots = configured_media_roots()
    if not roots:
        abort(404)
    try:
        root = Path(roots[0]).resolve(strict=True)
        candidate = (root / relative).resolve(strict=True)
        candidate.relative_to(root)
        if not candidate.is_file() or candidate.is_symlink() or candidate.suffix.lower() != '.mp4':
            abort(404)
        return send_file(candidate, mimetype='video/mp4', conditional=True)
    except (OSError, RuntimeError, ValueError):
        abort(404)


@app.route('/api/creative-agent/jobs/<job_id>/reference', methods=['GET'])
def api_creative_agent_reference(job_id):
    organization_id = _creative_agent_org_from_token()
    if not organization_id:
        return jsonify({'ok': False, 'message': 'Xác thực Agent thất bại.'}), 401
    job = CreativeAgentJob.query.filter_by(
        id=job_id, organization_id=organization_id, status='running',
    ).first()
    if not job or not job.reference_relative_path or job.reference_root_index is None:
        return jsonify({'ok': False, 'message': 'Tác vụ không có ảnh tham chiếu.'}), 404
    roots = configured_media_roots()
    if job.reference_root_index < 0 or job.reference_root_index >= len(roots):
        return jsonify({'ok': False, 'message': 'Kho ảnh tham chiếu không còn khả dụng.'}), 404
    try:
        root = Path(roots[job.reference_root_index]).resolve(strict=True)
        relative = Path(job.reference_relative_path)
        if relative.is_absolute() or any(part in {'', '.', '..'} for part in relative.parts):
            abort(404)
        candidate = (root / relative).resolve(strict=True)
        candidate.relative_to(root)
        if not candidate.is_file() or candidate.is_symlink() or candidate.suffix.lower() not in {'.png', '.jpg', '.jpeg', '.webp'}:
            abort(404)
        if candidate.stat().st_size > 10 * 1024 * 1024:
            return jsonify({'ok': False, 'message': 'Ảnh tham chiếu vượt giới hạn 10 MB.'}), 413
        raw = candidate.read_bytes()
        with Image.open(io.BytesIO(raw)) as image_check:
            if image_check.format not in {'PNG', 'JPEG', 'WEBP'}:
                abort(415)
            if image_check.width > 4096 or image_check.height > 4096:
                abort(415)
            image_check.verify()
        return jsonify({
            'ok': True, 'filename': candidate.name,
            'image_base64': base64.b64encode(raw).decode('ascii'),
        })
    except (OSError, RuntimeError, ValueError, UnidentifiedImageError, Image.DecompressionBombError):
        return jsonify({'ok': False, 'message': 'Không đọc được ảnh tham chiếu hợp lệ.'}), 415


@app.route('/api/creative-agent/jobs/<job_id>/complete', methods=['POST'])
def api_creative_agent_complete(job_id):
    organization_id = _creative_agent_org_from_token()
    if not organization_id:
        return jsonify({'ok': False, 'message': 'Xác thực Agent thất bại.'}), 401
    job = CreativeAgentJob.query.filter_by(
        id=job_id, organization_id=organization_id, status='running',
    ).first()
    if not job:
        return jsonify({'ok': False, 'message': 'Không tìm thấy tác vụ đang chạy.'}), 404
    payload = request.get_json(silent=True) or {}
    try:
        raw = base64.b64decode(str(payload.get('image_base64') or ''), validate=True)
    except (ValueError, TypeError):
        return jsonify({'ok': False, 'message': 'Dữ liệu ảnh không hợp lệ.'}), 400
    if not raw or len(raw) > 5 * 1024 * 1024:
        return jsonify({'ok': False, 'message': 'Ảnh rỗng hoặc vượt giới hạn 5 MB.'}), 413
    try:
        with Image.open(io.BytesIO(raw)) as image_check:
            if image_check.format not in {'PNG', 'JPEG'}:
                raise ValueError('Định dạng ảnh không hỗ trợ.')
            if image_check.width < 1 or image_check.height < 1 or image_check.width > 4096 or image_check.height > 4096:
                raise ValueError('Kích thước ảnh vượt giới hạn 4096 × 4096.')
            image_check.verify()
            extension = 'png' if image_check.format == 'PNG' else 'jpg'
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError):
        return jsonify({'ok': False, 'message': 'Tệp ảnh không hợp lệ hoặc vượt giới hạn giải mã.'}), 415
    roots = configured_media_roots()
    if not roots:
        return jsonify({'ok': False, 'message': 'Chưa cấu hình thư mục media.'}), 503
    output_dir = Path(roots[0]) / 'AI_GENERATED'
    output_dir.mkdir(parents=True, exist_ok=True)
    filename = 'agent_' + job.id.replace('-', '') + '.' + extension
    destination = output_dir / filename
    temporary = destination.with_suffix(destination.suffix + '.tmp')
    try:
        with open(temporary, 'xb') as handle:
            handle.write(raw)
        os.replace(temporary, destination)
    except OSError:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
        return jsonify({'ok': False, 'message': 'Không lưu được ảnh vào thư viện.'}), 500
    job.status = 'completed'
    job.result_path = str(Path('AI_GENERATED') / filename)
    job.finished_at = datetime.utcnow()
    db.session.commit()

    # Build a short video automatically from the generated image plus
    # same-brand images selected when the daily draft was created.
    video_result = None
    video_error = None
    try:
        draft = MarketingContentDraft.query.filter_by(
            id=job.draft_id, organization_id=organization_id,
        ).first()
        manifest = json.loads(draft.media_manifest or '[]') if draft else []
        roots = configured_media_roots()
        selected = [
            {'root_index': item.get('root_index'), 'relative_path': item.get('relative_path')}
            for item in manifest
            if item.get('media_type') == 'image'
            and (item.get('brand') or '').upper() == job.brand.upper()
        ]
        generated_index = next((
            item for item in scan_media_roots(roots, limit=1000)
            if item.get('relative_path') == job.result_path
            and item.get('media_type') == 'image'
        ), None)
        if generated_index:
            selected.append({
                'root_index': generated_index['root_index'],
                'relative_path': generated_index['relative_path'],
            })
        if selected:
            video_result = build_slideshow(
                selected[:8], roots, aspect='square',
                seconds_per_scene=3.5, transition=0.5,
            )
            job.video_path = video_result['relative_path']
            db.session.commit()
    except Exception as error:
        video_error = str(error)[:300]
        logger.exception('Automatic marketing video build failed for Agent job %s.', job.id)
    return jsonify({
        'ok': True, 'status': job.status, 'relative_path': job.result_path,
        'video_path': job.video_path, 'video_error': video_error,
    })


@app.route('/marketing/creative/agent/jobs/<job_id>/preview', methods=['GET'])
@admin_required
def marketing_creative_agent_preview(job_id):
    """Serve only the completed image belonging to this organization."""
    job = CreativeAgentJob.query.filter_by(
        id=job_id, organization_id=active_organization_id(), status='completed',
    ).first_or_404()
    relative = Path(job.result_path or '')
    if relative.is_absolute() or not relative.parts or any(part in {'', '.', '..'} for part in relative.parts):
        abort(404)
    roots = configured_media_roots()
    if not roots:
        abort(404)
    try:
        root = Path(roots[0]).resolve(strict=True)
        candidate = (root / relative).resolve(strict=True)
        candidate.relative_to(root)
        if not candidate.is_file() or candidate.is_symlink():
            abort(404)
        suffix = candidate.suffix.lower()
        if suffix not in {'.png', '.jpg', '.jpeg'}:
            abort(404)
    except (OSError, RuntimeError, ValueError):
        abort(404)
    return send_file(
        candidate, mimetype='image/png' if suffix == '.png' else 'image/jpeg',
        as_attachment=False, conditional=True,
    )


@app.route('/api/creative-agent/jobs/<job_id>/fail', methods=['POST'])
def api_creative_agent_fail(job_id):
    organization_id = _creative_agent_org_from_token()
    if not organization_id:
        return jsonify({'ok': False, 'message': 'Xác thực Agent thất bại.'}), 401
    job = CreativeAgentJob.query.filter_by(
        id=job_id, organization_id=organization_id, status='running',
    ).first()
    if not job:
        return jsonify({'ok': False, 'message': 'Không tìm thấy tác vụ đang chạy.'}), 404
    payload = request.get_json(silent=True) or {}
    job.status = 'failed'
    job.error_message = str(payload.get('message') or 'Agent không hoàn thành tác vụ.')[:500]
    job.finished_at = datetime.utcnow()
    db.session.commit()
    return jsonify({'ok': True, 'status': job.status})


@app.route('/marketing/creative/auto', methods=['POST'])
@admin_required
def ai_marketing_creative_auto():
    """Create an image prompt with local Ollama and submit a standard ComfyUI workflow."""
    payload = request.get_json(silent=True) or {}
    topic = str(payload.get('topic') or '').strip()
    brand = str(payload.get('brand') or 'IHATA').strip().upper()
    try:
        draft_id = int(payload.get('draft_id') or 0)
    except (TypeError, ValueError):
        draft_id = 0
    if draft_id:
        draft = MarketingContentDraft.query.filter_by(
            id=draft_id, organization_id=active_organization_id(),
        ).first()
        if not draft:
            return jsonify({'ok': False, 'message': 'Không tìm thấy bản nháp trong CRM.'}), 404
        topic = 'Bài đăng: ' + draft.title + '. Chủ đề: ' + draft.topic + '. Nội dung: ' + draft.body[:1800]
    try:
        width, steps = int(payload.get('size') or 512), int(payload.get('steps') or 20)
    except (TypeError, ValueError):
        return jsonify({'ok': False, 'message': 'Thông số ảnh không hợp lệ.'}), 400
    if not topic or len(topic) > 4000:
        return jsonify({'ok': False, 'message': 'Chủ đề không hợp lệ hoặc vượt 4.000 ký tự.'}), 400
    if brand not in {'IHATA', 'ROSAROCK'} or width not in {512, 640} or steps not in {15, 20, 25}:
        return jsonify({'ok': False, 'message': 'Thương hiệu hoặc thông số không hợp lệ.'}), 400
    try:
        endpoint = os.environ.get('CRM_MARKETING_AI_URL', 'http://127.0.0.1:11434/api/generate').strip()
        parts = urlsplit(endpoint)
        if (parts.scheme != 'http' or parts.hostname not in {'127.0.0.1', 'localhost', '::1'}
                or parts.port != 11434 or parts.path != '/api/generate'):
            raise RuntimeError('AI prompt phải chạy qua Ollama cục bộ tại cổng 11434.')
        model = os.environ.get('CRM_MARKETING_AI_MODEL', 'qwen2.5:3b').strip()
        if not model or len(model) > 120:
            raise RuntimeError('CRM_MARKETING_AI_MODEL không hợp lệ.')
        brief = (
            'Bạn là giám đốc sáng tạo hình ảnh quảng cáo kiến trúc tại Việt Nam. '
            'Hãy viết MỘT prompt tạo ảnh hoàn chỉnh bằng TIẾNG VIỆT, không dùng tiếng Anh. '
            'Thương hiệu: ' + brand + '. Nội dung chiến dịch: ' + topic + '. '
            'Mô tả rõ bối cảnh kiến trúc Việt Nam chân thực, vị trí ứng dụng sơn đá trang trí, '
            'ánh sáng ban ngày tự nhiên, góc máy và phong cách nhiếp ảnh kiến trúc cao cấp. '
            'Ưu tiên hình ảnh chân thực, bố cục quảng cáo chuyên nghiệp. '
            'Không tự tạo chữ, logo, nhãn bao bì, chứng nhận, bảo hành, giá bán hoặc thông số kỹ thuật. '
            'Không watermark, không ảnh ghép, không giao diện. '
            'Chỉ trả về prompt tiếng Việt, không giải thích, không thêm tiêu đề.'
        )
        payload_bytes = json.dumps({
            'model': model, 'prompt': brief, 'stream': False,
            'options': {'temperature': 0.35},
        }).encode('utf-8')
        req = Request(endpoint, data=payload_bytes,
                      headers={'Content-Type': 'application/json', 'Accept': 'application/json'},
                      method='POST')
        with urlopen(req, timeout=90) as response:
            result = json.loads(response.read(1024 * 1024).decode('utf-8'))
        image_prompt = str(result.get('response') or '').strip()[:4000]
        if not image_prompt:
            raise RuntimeError('Ollama không trả về prompt hình ảnh.')
        checkpoint = os.environ.get('CRM_CREATIVE_CHECKPOINT', 'v1-5-pruned-emaonly-fp16.safetensors').strip()
        if not checkpoint or len(checkpoint) > 180:
            raise RuntimeError('Tên checkpoint ComfyUI không hợp lệ.')
        workflow = {
            '1': {'class_type': 'CheckpointLoaderSimple', 'inputs': {'ckpt_name': checkpoint}},
            '2': {'class_type': 'CLIPTextEncode', 'inputs': {'text': '{{PROMPT}}', 'clip': ['1', 1]}},
            '3': {'class_type': 'CLIPTextEncode', 'inputs': {'text': 'blurry, low quality, distorted architecture, deformed structure, watermark, text, artifacts', 'clip': ['1', 1]}},
            '4': {'class_type': 'EmptyLatentImage', 'inputs': {'width': width, 'height': width, 'batch_size': 1}},
            '5': {'class_type': 'KSampler', 'inputs': {'seed': '{{SEED}}', 'steps': steps, 'cfg': 7, 'sampler_name': 'euler', 'scheduler': 'normal', 'denoise': 1, 'model': ['1', 0], 'positive': ['2', 0], 'negative': ['3', 0], 'latent_image': ['4', 0]}},
            '6': {'class_type': 'VAEDecode', 'inputs': {'samples': ['5', 0], 'vae': ['1', 2]}},
            '7': {'class_type': 'SaveImage', 'inputs': {'filename_prefix': 'CRMHAY_AI', 'images': ['6', 0]}},
        }
        job = submit_creative_workflow(workflow, image_prompt, 'image')
    except (HTTPError, URLError, TimeoutError, UnicodeDecodeError, json.JSONDecodeError, RuntimeError, ValueError) as error:
        return jsonify({'ok': False, 'message': str(error) or 'Không thể chạy quy trình AI.'}), 503
    record_audit('marketing.creative_auto_started', 'ComfyUIJob', None,
                 {'prompt_id': job['prompt_id'], 'brand': brand, 'topic': topic[:500]},
                 organization_id=active_organization_id())
    db.session.commit()
    return jsonify({'ok': True, 'prompt_id': job['prompt_id'], 'generated_prompt': image_prompt})


@app.route('/marketing/creative/generate', methods=['POST'])
@admin_required
def ai_marketing_creative_generate():
    """Queue a trusted ComfyUI API workflow; generated assets never publish automatically."""
    raw_workflow = request.form.get('workflow_json') or ''
    prompt = (request.form.get('prompt') or '').strip()
    media_kind = (request.form.get('media_kind') or 'image').strip().lower()
    if len(raw_workflow.encode('utf-8')) > 2 * 1024 * 1024:
        flash('Workflow vượt giới hạn 2 MB.', 'warning')
        return redirect(url_for('ai_marketing'))
    try:
        workflow = json.loads(raw_workflow)
        job = submit_creative_workflow(workflow, prompt, media_kind)
    except (TypeError, ValueError, json.JSONDecodeError, RuntimeError) as error:
        flash(f'Chưa gửi được tác vụ AI Creative: {error}', 'warning')
        return redirect(url_for('ai_marketing'))
    record_audit(
        'marketing.creative_job_queued', 'ComfyUIJob', None,
        {'prompt_id': job['prompt_id'], 'media_kind': job['media_kind']},
        organization_id=active_organization_id(),
    )
    db.session.commit()
    if request.accept_mimetypes.best == 'application/json':
        return jsonify({
            'ok': True,
            'prompt_id': job['prompt_id'],
            'media_kind': job['media_kind'],
            'message': job['message'],
        })
    flash(
        f"Đã gửi tác vụ {job['media_kind']} đến ComfyUI. Mã tác vụ: {job['prompt_id']}. "
        'Tệp tạo ra chưa được duyệt hoặc xuất bản.',
        'success',
    )
    return redirect(url_for('ai_marketing'))


@app.route('/marketing/media/library')
@admin_required
def ai_marketing_media_library():
    """Read-only listing of media from administrator-configured local folders."""
    roots = configured_media_roots()
    items = scan_media_roots(roots)
    return jsonify({
        'items': items,
        'count': len(items),
        'indexed_count': len(items),
        'root_count': len(roots),
        'configured': bool(roots),
        'root_available': bool(roots),
        'limit': 500,
        'limit_reached': len(items) >= 500,
        'read_only': True,
    })


@app.route('/marketing/media/preview')
@admin_required
def ai_marketing_media_preview():
    """Serve only files present in the current safe media index."""
    roots = configured_media_roots()
    try:
        root_index = int(request.args.get('root', '-1'))
    except (TypeError, ValueError):
        abort(404)
    relative_path = (request.args.get('path') or '').strip()
    if root_index < 0 or root_index >= len(roots) or not relative_path:
        abort(404)
    item = next((
        entry for entry in scan_media_roots(roots)
        if entry.get('root_index') == root_index
        and entry.get('relative_path') == relative_path
    ), None)
    if not item:
        abort(404)
    root = roots[root_index]
    candidate = root / Path(relative_path)
    try:
        resolved = candidate.resolve(strict=True)
        resolved.relative_to(root.resolve(strict=True))
        if candidate.is_symlink() or not resolved.is_file():
            abort(404)
    except (OSError, RuntimeError, ValueError):
        abort(404)
    return send_file(
        resolved,
        mimetype=mimetypes.guess_type(resolved.name)[0] or 'application/octet-stream',
        as_attachment=False,
        conditional=True,
        max_age=300,
    )


@app.route('/marketing')
@admin_required
def ai_marketing():
    organization_id = active_organization_id()
    drafts = MarketingContentDraft.query.filter_by(
        organization_id=organization_id,
    ).order_by(MarketingContentDraft.created_at.desc()).limit(50).all()
    pages = FacebookInboxPage.query.filter_by(
        organization_id=organization_id,
    ).order_by(FacebookInboxPage.page_name).all()
    daily_settings = MarketingDailyDraftSettings.query.filter_by(
        organization_id=organization_id,
    ).first()
    daily_runs = MarketingDailyDraftRun.query.filter_by(
        organization_id=organization_id,
    ).order_by(MarketingDailyDraftRun.local_date.desc()).limit(14).all()
    scheduler_available = os.environ.get('CRM_ENABLE_MARKETING_DAILY_SCHEDULER') == '1'
    creative_agent_jobs = CreativeAgentJob.query.filter_by(
        organization_id=organization_id,
    ).order_by(CreativeAgentJob.created_at.desc()).limit(10).all()
    return render_template(
        'ai_marketing.html', drafts=drafts, pages=pages,
        daily_settings=daily_settings, daily_runs=daily_runs,
        scheduler_available=scheduler_available,
        creative_agent_jobs=creative_agent_jobs,
    )


@app.route('/marketing/daily-settings', methods=['POST'])
@admin_required
def ai_marketing_daily_settings():
    organization_id = active_organization_id()
    enabled = request.form.get('enabled') == '1'
    auto_approve = request.form.get('auto_approve') == '1'
    daily_time = (request.form.get('daily_time') or '09:00').strip()
    if not re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d', daily_time):
        flash('Giờ tạo bản nháp không hợp lệ.', 'warning')
        return redirect(url_for('ai_marketing'))
    settings = MarketingDailyDraftSettings.query.filter_by(
        organization_id=organization_id,
    ).first()
    if settings is None:
        settings = MarketingDailyDraftSettings(organization_id=organization_id)
        db.session.add(settings)
    settings.enabled = enabled
    settings.auto_approve = auto_approve
    settings.daily_time = daily_time
    settings.updated_at = datetime.utcnow()
    db.session.flush()
    record_audit(
        'marketing.daily_settings_updated', 'MarketingDailyDraftSettings',
        settings.id, {'enabled': enabled, 'daily_time': daily_time},
        organization_id=organization_id,
    )
    db.session.commit()
    if enabled and os.environ.get('CRM_ENABLE_MARKETING_DAILY_SCHEDULER') != '1':
        flash('Đã lưu lịch, nhưng máy chủ chưa bật CRM_ENABLE_MARKETING_DAILY_SCHEDULER=1. Chưa phát sinh bản nháp tự động.', 'warning')
    else:
        flash('Đã lưu cài đặt lịch tạo bản nháp hằng ngày. Không có bài nào được tự đăng.', 'success')
    return redirect(url_for('ai_marketing'))


@app.route('/marketing/drafts/generate', methods=['POST'])
@admin_required
def ai_marketing_generate():
    organization_id = active_organization_id()
    topic = (request.form.get('topic') or '').strip()
    if not topic or len(topic) > 500:
        flash('Nhập chủ đề marketing (tối đa 500 ký tự).', 'warning')
        return redirect(url_for('ai_marketing'))
    requested_page_ids = list(dict.fromkeys(
        value.strip() for value in request.form.getlist('page_ids') if value.strip()
    ))
    if len(requested_page_ids) > 7:
        flash('Mỗi bản nháp chỉ được gắn tối đa 7 Fanpage.', 'warning')
        return redirect(url_for('ai_marketing'))
    pages = FacebookInboxPage.query.filter(
        FacebookInboxPage.organization_id == organization_id,
        FacebookInboxPage.page_id.in_(requested_page_ids),
    ).order_by(FacebookInboxPage.page_name).all() if requested_page_ids else []
    if not pages:
        flash('Chọn ít nhất một Fanpage đã kết nối trước khi tạo nội dung.', 'warning')
        return redirect(url_for('ai_marketing'))
    selected_media_raw = (request.form.get('selected_media') or '').strip()
    selected_media = []
    if selected_media_raw:
        try:
            submitted_media = json.loads(selected_media_raw)
        except (TypeError, ValueError):
            flash('Danh sách tư liệu được chọn không hợp lệ.', 'warning')
            return redirect(url_for('ai_marketing'))
        if not isinstance(submitted_media, list) or len(submitted_media) > 8:
            flash('Mỗi bản nháp chỉ được chọn tối đa 8 ảnh/video.', 'warning')
            return redirect(url_for('ai_marketing'))
        roots = configured_media_roots()
        current_index = scan_media_roots(roots)
        for entry in submitted_media:
            if not isinstance(entry, dict):
                flash('Thông tin tư liệu không hợp lệ.', 'warning')
                return redirect(url_for('ai_marketing'))
            try:
                root_index = int(entry.get('root_index'))
            except (TypeError, ValueError):
                flash('Tư liệu được chọn không còn hợp lệ. Hãy quét lại thư viện.', 'warning')
                return redirect(url_for('ai_marketing'))
            relative_path = entry.get('relative_path')
            if not isinstance(relative_path, str) or not relative_path or len(relative_path) > 1000:
                flash('Đường dẫn tư liệu không hợp lệ.', 'warning')
                return redirect(url_for('ai_marketing'))
            matched = next((item for item in current_index
                if item.get('root_index') == root_index
                and item.get('relative_path') == relative_path), None)
            if not matched:
                flash('Có tư liệu không còn trong thư viện. Hãy quét lại và chọn lại.', 'warning')
                return redirect(url_for('ai_marketing'))
            selected_media.append({
                'name': matched['name'],
                'relative_path': matched['relative_path'],
                'root_index': matched['root_index'],
                'media_type': matched['media_type'],
                'brand': matched.get('brand'),
                'sample_code': matched.get('sample_code'),
                'category': matched.get('category'),
            })
        brands = {item['brand'] for item in selected_media if item.get('brand')}
        samples = {item['sample_code'] for item in selected_media if item.get('sample_code')}
        if len(brands) > 1 or len(samples) > 1:
            flash('Không thể trộn tư liệu khác thương hiệu hoặc khác mã mẫu trong cùng một bản nháp.', 'warning')
            return redirect(url_for('ai_marketing'))
        topic_norm = _normalized_marketing_text(topic)
        if brands and not any(_normalized_marketing_text(brand) in topic_norm for brand in brands):
            flash('Chủ đề phải nêu đúng thương hiệu của tư liệu đã chọn.', 'warning')
            return redirect(url_for('ai_marketing'))
        if samples and not any(_normalized_marketing_text(code) in topic_norm for code in samples):
            flash('Chủ đề phải có đúng mã mẫu của tư liệu đã chọn.', 'warning')
            return redirect(url_for('ai_marketing'))
    generation_topic = topic
    if selected_media:
        media_context = '; '.join(
            f"{item['name']} (thương hiệu: {item.get('brand') or 'chưa xác định'}, "
            f"mã mẫu: {item.get('sample_code') or 'chưa xác định'}, "
            f"loại: {item['media_type']})" for item in selected_media
        )
        generation_topic += (
            '\\nTư liệu thực tế được người dùng chọn: ' + media_context
            + '. Chỉ mô tả đúng tư liệu này; không suy đoán đặc tính, giá hoặc cam kết.'
        )
    try:
        title, body = generate_marketing_copy_with_local_ai(
            generation_topic, [page.page_name for page in pages],
        )
    except RuntimeError as error:
        flash(str(error), 'danger')
        return redirect(url_for('ai_marketing'))
    scheduled_value = (request.form.get('scheduled_at') or '').strip()
    scheduled_at = None
    if scheduled_value:
        try:
            scheduled_at = datetime.strptime(scheduled_value, '%Y-%m-%dT%H:%M')
        except ValueError:
            flash('Thời gian dự kiến không hợp lệ.', 'warning')
            return redirect(url_for('ai_marketing'))
    draft = MarketingContentDraft(
        organization_id=organization_id, title=title, topic=topic, body=body,
        target_page_ids=json.dumps([page.page_id for page in pages]),
        media_mode='hybrid', media_manifest=json.dumps(selected_media, ensure_ascii=False),
        status='pending_review', scheduled_at=scheduled_at,
        created_by=current_user().id,
    )
    db.session.add(draft)
    record_audit(
        'marketing.draft_generated', 'MarketingContentDraft',
        details={'topic': topic, 'target_page_count': len(pages)},
        organization_id=organization_id,
    )
    db.session.commit()
    flash('Đã tạo bản nháp bằng AI. Bài chưa được đăng; cần duyệt trước.', 'success')
    return redirect(url_for('ai_marketing'))


@app.route('/marketing/drafts/<int:draft_id>/review', methods=['POST'])
@admin_required
def ai_marketing_review(draft_id):
    organization_id = active_organization_id()
    draft = MarketingContentDraft.query.filter_by(
        id=draft_id, organization_id=organization_id,
    ).first_or_404()
    action = (request.form.get('action') or '').strip()
    if draft.status != 'pending_review':
        flash('Chỉ bản nháp đang chờ duyệt mới được thay đổi trạng thái.', 'warning')
        return redirect(url_for('ai_marketing'))
    if action == 'save':
        title = (request.form.get('title') or '').strip()
        body = (request.form.get('body') or '').strip()
        if not title or len(title) > 240 or not body or len(body) > 12000:
            flash('Tiêu đề hoặc nội dung không hợp lệ (tối đa 240/12.000 ký tự).', 'warning')
            return redirect(url_for('ai_marketing'))
        draft.title = title
        draft.body = body
        draft.updated_at = datetime.utcnow()
        record_audit(
            'marketing.draft_edited', 'MarketingContentDraft', draft.id,
            organization_id=organization_id,
        )
        db.session.commit()
        flash('Đã lưu chỉnh sửa. Bản nháp vẫn chờ duyệt.', 'success')
        return redirect(url_for('ai_marketing'))
    elif action == 'approve':
        draft.status = 'approved'
        message = 'Đã duyệt bản nháp. Bài vẫn chưa được đăng lên Facebook.'
        audit_action = 'marketing.draft_approved'
    elif action == 'reject':
        draft.status = 'rejected'
        message = 'Đã từ chối bản nháp.'
        audit_action = 'marketing.draft_rejected'
    else:
        abort(400)
    draft.reviewed_by = current_user().id
    draft.reviewed_at = datetime.utcnow()
    draft.updated_at = datetime.utcnow()
    record_audit(
        audit_action, 'MarketingContentDraft', draft.id,
        organization_id=organization_id,
    )
    db.session.commit()
    flash(message, 'success')
    return redirect(url_for('ai_marketing'))


@app.route('/messages/settings')
@admin_required
def facebook_messenger_settings():
    organization_id = active_organization_id()
    facebook_pages = FacebookInboxPage.query.filter_by(
        organization_id=organization_id,
    ).order_by(FacebookInboxPage.page_name, FacebookInboxPage.page_id).all()
    sales_users = User.query.filter_by(
        organization_id=organization_id,
        role='sales',
        is_active=True,
    ).order_by(User.username).all()
    customer_counts = {}
    for page in facebook_pages:
        same_name_pages = FacebookInboxPage.query.filter_by(
            organization_id=organization_id,
            page_name=page.page_name,
        ).count()
        customer_query = Customer.query.filter_by(
            organization_id=organization_id,
            source='facebook',
        )
        if same_name_pages == 1:
            customer_query = customer_query.filter(
                Customer.page_name == page.page_name,
                db.or_(
                    Customer.phone_source_page_id.is_(None),
                    Customer.phone_source_page_id == page.page_id,
                ),
            )
        else:
            customer_query = customer_query.filter(
                Customer.phone_source_page_id == page.page_id,
            )
        customer_counts[page.page_id] = customer_query.count()
    return render_template(
        'facebook_messenger_settings.html',
        facebook_pages=facebook_pages,
        sales_users=sales_users,
        page_customer_counts=customer_counts,
        facebook_app_secret_configured=bool(
            get_organization_setting_value('FACEBOOK_APP_SECRET', organization_id)
        ),
        facebook_webhook_token_configured=bool(
            get_organization_setting_value('FACEBOOK_WEBHOOK_VERIFY_TOKEN', organization_id)
        ),
        facebook_webhook_callback_url=(
            os.environ.get('FACEBOOK_WEBHOOK_CALLBACK_URL')
            or 'https://crmhay.cloud/webhooks/facebook'
        ),
        csrf_value=csrf_token(),
    )


@app.route(
    '/messages/settings/pages/<string:page_id>/assignment', methods=['POST'],
)
@admin_required
def save_facebook_page_assignment(page_id):
    organization_id = active_organization_id()
    page = FacebookInboxPage.query.filter_by(
        organization_id=organization_id,
        page_id=page_id,
    ).first_or_404()
    raw_user_id = (request.form.get('assigned_user_id') or '').strip()
    sales_user = None
    if raw_user_id:
        try:
            user_id = int(raw_user_id)
        except ValueError:
            flash('Chọn một tài khoản Sales hợp lệ.', 'danger')
            return redirect(url_for('facebook_messenger_settings'))
        sales_user = User.query.filter_by(
            id=user_id,
            organization_id=organization_id,
            role='sales',
            is_active=True,
        ).first()
        if not sales_user:
            flash('Tài khoản Sales không hợp lệ hoặc đã bị vô hiệu hóa.', 'danger')
            return redirect(url_for('facebook_messenger_settings'))

    page.assigned_user_id = sales_user.id if sales_user else None
    page.updated_at = datetime.utcnow()
    affected_customers = 0
    has_ambiguous_page_name = False
    if sales_user:
        same_name_pages = FacebookInboxPage.query.filter_by(
            organization_id=organization_id,
            page_name=page.page_name,
        ).count()
        has_ambiguous_page_name = same_name_pages > 1
        customer_query = Customer.query.filter(
            Customer.organization_id == organization_id,
            Customer.source == 'facebook',
        )
        if has_ambiguous_page_name:
            customer_query = customer_query.filter(
                Customer.phone_source_page_id == page.page_id,
            )
        else:
            customer_query = customer_query.filter(
                Customer.page_name == page.page_name,
                db.or_(
                    Customer.phone_source_page_id.is_(None),
                    Customer.phone_source_page_id == page.page_id,
                ),
            )
        if sales_user:
            affected_customers = customer_query.update(
                {
                    Customer.assigned_user_id: sales_user.id,
                    Customer.auto_assigned_page_id: page.page_id,
                },
                synchronize_session=False,
            )
    record_audit(
        'facebook.page_sales_assignment',
        'FacebookInboxPage',
        page.id,
        details={
            'page_id': page.page_id,
            'page_name': page.page_name,
            'assigned_user_id': sales_user.id if sales_user else None,
            'affected_customers': affected_customers,
            'unidentified_customers_skipped_for_duplicate_page_name':
                has_ambiguous_page_name,
        },
        organization_id=organization_id,
    )
    db.session.commit()
    if not sales_user:
        flash(
            'Đã tắt tự động phân công cho Page; phân công khách hiện có được giữ nguyên.',
            'success',
        )
    elif has_ambiguous_page_name:
        flash(
            f'Đã lưu tự động theo ID Page và gán {affected_customers} khách có '
            'nguồn Page ID rõ ràng. Các khách chỉ nhận diện bằng tên bị bỏ qua '
            'vì có nhiều Page trùng tên.',
            'warning',
        )
    else:
        flash(
            f'Đã gán {affected_customers} khách hiện có và khách mới của Page '
            f'cho Sales {sales_user.username}.',
            'success',
        )
    return redirect(url_for('facebook_messenger_settings'))


@app.route('/messages/settings/webhook', methods=['POST'])
@admin_required
def save_facebook_webhook_settings():
    organization_id = active_organization_id()
    app_secret = (request.form.get('app_secret') or '').strip()
    verify_token = (request.form.get('verify_token') or '').strip()
    if len(app_secret) > 500 or len(verify_token) > 200:
        flash('Thông tin cấu hình Facebook quá dài.', 'danger')
        return redirect(url_for('facebook_messenger_settings'))

    updated_keys = []
    for key, value, description in (
        ('FACEBOOK_APP_SECRET', app_secret, 'Meta App Secret cho xác thực webhook'),
        (
            'FACEBOOK_WEBHOOK_VERIFY_TOKEN', verify_token,
            'Verify Token dùng khi đăng ký Meta Webhooks',
        ),
    ):
        if not value:
            continue
        setting = Setting.query.filter_by(
            organization_id=organization_id, key=key,
        ).first()
        if setting:
            setting.value = value
            setting.description = description
        else:
            db.session.add(Setting(
                organization_id=organization_id,
                key=key,
                value=value,
                description=description,
            ))
        updated_keys.append(key)

    if updated_keys:
        record_audit(
            'facebook.webhook_configure', 'Setting',
            details={'keys': updated_keys},
        )
        db.session.commit()
        flash('Đã lưu cấu hình webhook Facebook. Giá trị bí mật được ẩn.', 'success')
    else:
        flash('Nhập App Secret hoặc Verify Token để cập nhật cấu hình.', 'warning')
    return redirect(url_for('facebook_messenger_settings'))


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
    is_sensitive = (
        s.key.startswith('FACEBOOK_')
        and any(secret_name in s.key for secret_name in ('TOKEN', 'SECRET', 'VERIFY'))
    )
    if request.method == 'POST':
        value = request.form.get('value')
        if not is_sensitive or value:
            s.value = value
        s.description = request.form.get('description')
        record_audit('setting.update', 'Setting', s.id, {'key': s.key})
        db.session.commit()
        flash('Đã cập nhật setting', 'success')
        return redirect(url_for('settings'))
    return render_template('setting_form.html', s=s, is_sensitive=is_sensitive)


def facebook_inbox_conversation_json(conversation):
    customer = conversation.customer
    labels = []
    try:
        labels = json.loads(conversation.labels or '[]')
    except (TypeError, ValueError):
        labels = []
    assigned_user = (
        User.query.filter_by(
            id=customer.assigned_user_id,
            organization_id=conversation.organization_id,
        ).first()
        if customer and customer.assigned_user_id else None
    )
    return {
        'id': conversation.id,
        'page_id': conversation.page_id,
        'page_name': conversation.page_name,
        'customer_id': customer.id if customer else None,
        'customer_name': (
            customer.name if customer else conversation.participant_name
        ) or 'Khách hàng Facebook',
        'participant_id': conversation.participant_id,
        'last_message_at': (
            conversation.last_message_at.isoformat()
            if conversation.last_message_at else None
        ),
        'last_message_text': conversation.last_message_text or '',
        'status': conversation.status,
        'is_unread': conversation.is_unread,
        'labels': labels if isinstance(labels, list) else [],
        'assigned_user_id': assigned_user.id if assigned_user else None,
        'assigned_username': assigned_user.username if assigned_user else None,
        'assigned_user_name': (
            assigned_user.full_name or assigned_user.username
            if assigned_user else None
        ),
        'updated_at': conversation.updated_at.isoformat() if conversation.updated_at else None,
    }


def get_visible_facebook_inbox_conversation(conversation_id):
    conversation = FacebookInboxConversation.query.filter_by(
        id=conversation_id,
        organization_id=active_organization_id(),
    ).first_or_404()
    user = current_user()
    if user.role != 'admin' and (
        not conversation.customer
        or conversation.customer.assigned_user_id != user.id
    ):
        abort(404)
    return conversation


def process_facebook_webhook_message(
    organization_id, page, event, page_sales_assignments=None,
):
    page_sales_assignments = page_sales_assignments or {}
    page_id = str(page.get('id') or '')
    sender_id = str((event.get('sender') or {}).get('id') or '')
    recipient_id = str((event.get('recipient') or {}).get('id') or '')
    if not page_id or not sender_id:
        return

    is_page_sender = sender_id == page_id
    participant_id = recipient_id if is_page_sender else sender_id
    if not participant_id:
        return
    existing_conversation = FacebookInboxConversation.query.filter_by(
        organization_id=organization_id,
        page_id=page_id,
        participant_id=participant_id,
    ).first()
    conversation_id = (
        existing_conversation.conversation_id
        if existing_conversation else f'psid:{participant_id}'
    )
    customer = Customer.query.filter_by(
        organization_id=organization_id,
        facebook_id=participant_id,
    ).first()
    message = event.get('message') or {}
    postback = event.get('postback') or {}
    if not message and postback:
        postback_text = postback.get('title') or postback.get('payload') or 'Khách đã chọn một mục.'
        event_timestamp = event.get('timestamp') or datetime.utcnow().timestamp() * 1000
        synthetic_id = hashlib.sha256(
            f'{participant_id}:{event_timestamp}:{postback_text}'.encode('utf-8')
        ).hexdigest()
        message = {'mid': f'postback:{synthetic_id}', 'text': str(postback_text)}
    if not message:
        return

    timestamp = event.get('timestamp')
    raw_message = {
        'id': message.get('mid') or message.get('message_id'),
        'from': {
            'id': sender_id,
            'name': customer.name if customer and not is_page_sender else '',
        },
        'message': message.get('text') or '',
        'attachments': message.get('attachments') or [],
        'created_time': timestamp,
    }
    if not raw_message['id']:
        return
    participants = [
        {'id': page_id, 'name': page.get('name') or 'Facebook Page'},
        {
            'id': participant_id,
            'name': customer.name if customer else 'Khách hàng Facebook',
        },
    ]
    upsert_facebook_inbox_conversation(
        organization_id,
        page,
        {
            'id': conversation_id,
            'participants': {'data': participants},
            'messages': {'data': [raw_message]},
        },
        mark_unread=not is_page_sender,
        page_sales_assignments=page_sales_assignments,
    )


@app.route('/messages')
def facebook_inbox():
    user = current_user()
    is_admin = user.role == 'admin'
    sales_users = (
        visible_user_query().filter_by(
            role='sales', is_active=True,
        ).order_by(User.username).all()
        if is_admin else []
    )
    return render_template(
        'facebook_inbox.html',
        is_admin=is_admin,
        sales_users=sales_users,
        csrf_value=csrf_token(),
    )


@app.route('/api/messenger/pages')
def facebook_inbox_pages():
    pages = FacebookInboxPage.query.filter_by(
        organization_id=active_organization_id(),
    ).order_by(FacebookInboxPage.page_name).all()
    return {
        'pages': [{'id': page.page_id, 'name': page.page_name} for page in pages],
    }


@app.route('/api/messenger/unread-count')
def facebook_inbox_unread_count():
    user = current_user()
    query = FacebookInboxConversation.query.filter_by(
        organization_id=active_organization_id(),
        is_unread=True,
    )
    if user.role != 'admin':
        query = query.join(
            FacebookInboxConversation.customer,
        ).filter(Customer.assigned_user_id == user.id)
    return {'unread_count': query.count()}


@app.route('/api/messenger/conversations')
def facebook_inbox_conversations():
    user = current_user()
    query = FacebookInboxConversation.query.filter_by(
        organization_id=active_organization_id(),
    ).options(selectinload(FacebookInboxConversation.customer))
    customer_joined = False
    if user.role != 'admin':
        query = query.join(
            FacebookInboxConversation.customer,
        ).filter(Customer.assigned_user_id == user.id)
        customer_joined = True

    page_id = (request.args.get('page_id') or '').strip()
    if page_id:
        query = query.filter(FacebookInboxConversation.page_id == page_id)
    status = (request.args.get('status') or 'open').strip()
    if status in {'open', 'closed'}:
        query = query.filter(FacebookInboxConversation.status == status)
    elif status == 'unread':
        query = query.filter(FacebookInboxConversation.is_unread.is_(True))
    search = (request.args.get('q') or '').strip()[:100]
    if search:
        if not customer_joined:
            query = query.outerjoin(FacebookInboxConversation.customer)
        query = query.filter(db.or_(
            Customer.name.ilike(f'%{search}%'),
            FacebookInboxConversation.last_message_text.ilike(f'%{search}%'),
            FacebookInboxConversation.participant_id.ilike(f'%{search}%'),
        ))
    conversations = query.order_by(
        FacebookInboxConversation.is_unread.desc(),
        FacebookInboxConversation.last_message_at.desc().nullslast(),
        FacebookInboxConversation.updated_at.desc(),
    ).limit(300).all()
    return {
        'conversations': [
            facebook_inbox_conversation_json(conversation)
            for conversation in conversations
        ],
    }


@app.route('/api/customers/<int:c_id>/messenger/conversations')
def customer_messenger_conversations(c_id):
    customer = get_visible_customer(c_id)
    conversations = FacebookInboxConversation.query.filter_by(
        organization_id=active_organization_id(),
        customer_id=customer.id,
    ).options(
        selectinload(FacebookInboxConversation.customer),
    ).order_by(
        FacebookInboxConversation.is_unread.desc(),
        FacebookInboxConversation.last_message_at.desc().nullslast(),
        FacebookInboxConversation.updated_at.desc(),
    ).all()
    return {
        'conversations': [
            facebook_inbox_conversation_json(conversation)
            for conversation in conversations
        ],
    }


@app.route('/api/messenger/conversations/<int:conversation_id>')
def facebook_inbox_thread(conversation_id):
    conversation = get_visible_facebook_inbox_conversation(conversation_id)
    messages = FacebookInboxMessage.query.filter_by(
        organization_id=conversation.organization_id,
        inbox_conversation_id=conversation.id,
    ).order_by(FacebookInboxMessage.created_at.desc()).limit(200).all()
    messages.reverse()
    return {
        'conversation': facebook_inbox_conversation_json(conversation),
        'messages': [{
            'id': message.id,
            'direction': message.direction,
            'text': message.message_text or '',
            'sender_name': message.sender_name or '',
            'attachments': json.loads(message.attachments or '[]'),
            'created_at': message.created_at.isoformat(),
        } for message in messages],
    }


@app.route('/api/messenger/conversations/<int:conversation_id>', methods=['PATCH'])
def update_facebook_inbox_conversation(conversation_id):
    conversation = get_visible_facebook_inbox_conversation(conversation_id)
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return {'error': 'Dữ liệu cập nhật hội thoại không hợp lệ.'}, 400
    if 'status' in payload:
        status = payload.get('status')
        if status not in {'open', 'closed'}:
            return {'error': 'Trạng thái hội thoại không hợp lệ.'}, 400
        conversation.status = status
    if 'is_unread' in payload:
        if not isinstance(payload.get('is_unread'), bool):
            return {'error': 'Giá trị đã đọc/chưa đọc không hợp lệ.'}, 400
        conversation.is_unread = payload['is_unread']
    if 'labels' in payload:
        labels = payload.get('labels')
        if not isinstance(labels, list) or len(labels) > 15:
            return {'error': 'Danh sách nhãn không hợp lệ.'}, 400
        cleaned_labels = []
        for label in labels:
            if not isinstance(label, str):
                return {'error': 'Nhãn không hợp lệ.'}, 400
            label = label.strip()[:40]
            if label and label not in cleaned_labels:
                cleaned_labels.append(label)
        conversation.labels = json.dumps(cleaned_labels, ensure_ascii=False)
    if 'assigned_user_id' in payload:
        if current_user().role != 'admin':
            return {'error': 'Chỉ Admin mới được phân công hội thoại.'}, 403
        assigned_user_id = payload.get('assigned_user_id')
        sales_user = None
        if assigned_user_id is not None:
            if not isinstance(assigned_user_id, int):
                return {'error': 'Tài khoản Sales không hợp lệ.'}, 400
            sales_user = User.query.filter_by(
                id=assigned_user_id,
                organization_id=active_organization_id(),
                role='sales',
                is_active=True,
            ).first()
            if not sales_user:
                return {'error': 'Tài khoản Sales không hợp lệ hoặc đã bị khóa.'}, 400
        if conversation.customer:
            conversation.customer.assigned_user_id = (
                sales_user.id if sales_user else None
            )
            conversation.customer.auto_assigned_page_id = None
        record_audit(
            'facebook.conversation_assign',
            'FacebookInboxConversation',
            conversation.id,
            {'assigned_user_id': sales_user.id if sales_user else None},
        )
    conversation.updated_at = datetime.utcnow()
    db.session.commit()
    return {'conversation': facebook_inbox_conversation_json(conversation)}


def send_facebook_inbox_text(conversation, text_message, actor_user_id=None):
    recipient_id = conversation.participant_id or (
        conversation.customer.facebook_id if conversation.customer else None
    )
    if not recipient_id:
        return {'error': 'Hội thoại chưa có mã khách hàng Facebook để gửi tin.'}, 409

    page_record = FacebookInboxPage.query.filter_by(
        organization_id=conversation.organization_id,
        page_id=conversation.page_id,
    ).first()
    if not page_record:
        return {'error': 'Page chưa được đồng bộ. Hãy đồng bộ hộp thư trước.'}, 409
    try:
        pages = get_facebook_inbox_pages()
        page = next(
            (item for item in pages if str(item.get('id')) == conversation.page_id),
            None,
        )
        if not page:
            return {'error': 'Page không còn quyền truy cập bằng token hiện tại.'}, 409
        page_token = page.get('access_token') or get_facebook_token()
        result = post_facebook_json(
            f'{conversation.page_id}/messages',
            page_token,
            {
                'recipient': {'id': recipient_id},
                'messaging_type': 'RESPONSE',
                'message': {'text': text_message},
            },
        )
    except (HTTPError, URLError, ValueError) as error:
        return {'error': str(error)}, 502

    if not isinstance(result, dict):
        return {'error': 'Facebook trả về phản hồi gửi tin không hợp lệ.'}, 502
    external_message_id = result.get('message_id')
    if not external_message_id:
        logger.error(
            'Facebook accepted inbox send without message_id for conversation %s.',
            conversation.id,
        )
        return {
            'error': (
                'Facebook đã phản hồi nhưng không trả mã tin nhắn. '
                'Kiểm tra Messenger trước khi gửi lại để tránh gửi trùng.'
            ),
        }, 502

    now = datetime.utcnow()
    db.session.add(FacebookInboxMessage(
        organization_id=conversation.organization_id,
        page_id=conversation.page_id,
        inbox_conversation_id=conversation.id,
        external_message_id=str(external_message_id),
        sender_id=conversation.page_id,
        sender_name=page_record.page_name,
        direction='outgoing',
        message_text=text_message,
        attachments='[]',
        created_at=now,
    ))
    conversation.last_message_at = now
    conversation.last_message_text = text_message
    conversation.status = 'open'
    conversation.is_unread = False
    conversation.updated_at = now
    if conversation.customer:
        db.session.add(MessageLog(
            organization_id=conversation.organization_id,
            customer_id=conversation.customer.id,
            sender_type='sales',
            channel='facebook',
            message=text_message,
            external_message_id=str(external_message_id),
            sent_at=now,
        ))
    record_audit(
        'facebook.message_send',
        'FacebookInboxConversation',
        conversation.id,
        {'page_id': conversation.page_id, 'message_id': str(external_message_id)},
        organization_id=conversation.organization_id,
        actor_user_id=actor_user_id,
    )
    db.session.commit()
    return {
        'message_id': str(external_message_id),
        'conversation': facebook_inbox_conversation_json(conversation),
    }, 200


@app.route('/api/messenger/conversations/<int:conversation_id>/send', methods=['POST'])
def send_facebook_inbox_message(conversation_id):
    conversation = get_visible_facebook_inbox_conversation(conversation_id)
    text_message = (request.form.get('message') or '').strip()
    uploaded_file = request.files.get('attachment')
    if text_message and uploaded_file and uploaded_file.filename:
        return {'error': 'Hãy gửi tin nhắn chữ và tệp đính kèm thành hai tin riêng.'}, 400
    if len(text_message) > 2000:
        return {'error': 'Tin nhắn không được vượt quá 2.000 ký tự.'}, 400
    if not text_message and not (uploaded_file and uploaded_file.filename):
        return {'error': 'Nhập nội dung hoặc chọn tệp đính kèm.'}, 400
    if text_message:
        return send_facebook_inbox_text(
            conversation,
            text_message,
            actor_user_id=current_user().id,
        )
    recipient_id = conversation.participant_id or (
        conversation.customer.facebook_id if conversation.customer else None
    )
    if not recipient_id:
        return {'error': 'Hội thoại chưa có mã khách hàng Facebook để gửi tin.'}, 409

    page_record = FacebookInboxPage.query.filter_by(
        organization_id=conversation.organization_id,
        page_id=conversation.page_id,
    ).first()
    if not page_record:
        return {'error': 'Page chưa được đồng bộ. Hãy đồng bộ hộp thư trước.'}, 409
    try:
        pages = get_facebook_inbox_pages()
        page = next(
            (item for item in pages if str(item.get('id')) == conversation.page_id),
            None,
        )
        if not page:
            return {'error': 'Page không còn quyền truy cập bằng token hiện tại.'}, 409
        page_token = page.get('access_token') or get_facebook_token()
        message_content = {}
        sent_file = None
        if uploaded_file and uploaded_file.filename:
            attachment_id, attachment_type, filename = upload_facebook_message_attachment(
                conversation.page_id, page_token, uploaded_file,
            )
            message_content = {
                'attachment': {
                    'type': attachment_type,
                    'payload': {'attachment_id': attachment_id},
                },
            }
            sent_file = {'type': attachment_type, 'name': filename, 'url': None}
        else:
            message_content = {'text': text_message}
        result = post_facebook_json(
            f'{conversation.page_id}/messages',
            page_token,
            {
                'recipient': {'id': recipient_id},
                'messaging_type': 'RESPONSE',
                'message': message_content,
            },
        )
    except (HTTPError, URLError, ValueError) as exc:
        return {'error': str(exc)}, 502

    external_message_id = result.get('message_id')
    if not external_message_id:
        logger.error(
            'Facebook accepted inbox send without message_id for conversation %s.',
            conversation.id,
        )
        return {
            'error': (
                'Facebook đã phản hồi nhưng không trả mã tin nhắn. '
                'Kiểm tra Messenger trước khi gửi lại để tránh gửi trùng.'
            ),
        }, 502

    now = datetime.utcnow()
    displayed_text = text_message or (
        f'Tệp đính kèm: {sent_file["name"]}' if sent_file else ''
    )
    db.session.add(FacebookInboxMessage(
        organization_id=conversation.organization_id,
        page_id=conversation.page_id,
        inbox_conversation_id=conversation.id,
        external_message_id=str(external_message_id),
        sender_id=conversation.page_id,
        sender_name=page_record.page_name,
        direction='outgoing',
        message_text=displayed_text,
        attachments=json.dumps([sent_file] if sent_file else [], ensure_ascii=False),
        created_at=now,
    ))
    conversation.last_message_at = now
    conversation.last_message_text = displayed_text
    conversation.status = 'open'
    conversation.is_unread = False
    conversation.updated_at = now
    if conversation.customer:
        db.session.add(MessageLog(
            organization_id=conversation.organization_id,
            customer_id=conversation.customer.id,
            sender_type='sales',
            channel='facebook',
            message=displayed_text or 'Tệp đính kèm',
            external_message_id=str(external_message_id),
            sent_at=now,
        ))
    record_audit(
        'facebook.message_send',
        'FacebookInboxConversation',
        conversation.id,
        {'page_id': conversation.page_id, 'message_id': str(external_message_id)},
    )
    db.session.commit()
    return {
        'message_id': str(external_message_id),
        'conversation': facebook_inbox_conversation_json(conversation),
    }


@app.route('/api/messenger/sync', methods=['POST'])
@admin_required
def facebook_inbox_sync():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return {'error': 'Dữ liệu đồng bộ không hợp lệ.'}, 400
    requested_page_id = payload.get('page_id')
    if requested_page_id is not None and not isinstance(requested_page_id, str):
        return {'error': 'Page ID không hợp lệ.'}, 400
    requested_page_id = (requested_page_id or '').strip() or None
    organization_id = active_organization_id()
    active_job = find_active_sync_job(
        organization_id, SYNC_TYPE_MESSENGER_INBOX,
    )
    if active_job:
        return {'job_id': active_job.id, 'message': 'Đang có tác vụ đồng bộ hộp thư Messenger.'}, 202
    job = SyncJob(
        id=str(uuid.uuid4()),
        organization_id=organization_id,
        sync_type=SYNC_TYPE_MESSENGER_INBOX,
        status='queued',
        message='Đồng bộ hộp thư Messenger đang chờ xử lý...',
    )
    db.session.add(job)
    db.session.commit()
    try:
        if celery:
            facebook_inbox_sync_task.delay(job.id, requested_page_id)
        else:
            threading.Thread(
                target=_run_facebook_inbox_sync,
                args=(job.id, requested_page_id),
                name='facebook-inbox-sync',
                daemon=True,
            ).start()
    except Exception:
        logger.exception('Could not queue Messenger inbox sync.')
        job.status = 'error'
        job.message = 'Không thể khởi chạy tác vụ đồng bộ Messenger.'
        job.finished_at = datetime.utcnow()
        db.session.commit()
        return {'error': job.message}, 503
    return {'job_id': job.id, 'message': 'Đã đưa tác vụ đồng bộ Messenger vào hàng đợi.'}, 202


def _run_facebook_inbox_sync(job_id, requested_page_id=None):
    with app.app_context():
        job = SyncJob.query.filter_by(id=job_id).first()
        if not job:
            return
        organization_id = job.organization_id
        g.organization_id = organization_id
        job.status = 'running'
        job.started_at = job.started_at or datetime.utcnow()
        job.message = 'Đồng bộ hộp thư Messenger: đang tải hội thoại và tin nhắn từ Facebook...'
        job.progress_message = job.message
        db.session.commit()

        def report_inbox_progress(page_index, page_total, conversation_count):
            current_job = SyncJob.query.filter_by(id=job_id).first()
            if not current_job:
                return
            current_job.message = (
                f'Đồng bộ hộp thư Messenger: Page {page_index}/{page_total}, '
                f'đã xử lý {conversation_count} hội thoại.'
            )
            current_job.progress_message = current_job.message
            current_job.progress_current = conversation_count
            current_job.progress_total = 0
            db.session.commit()

        try:
            imported, pages = sync_facebook_inbox(
                organization_id,
                requested_page_id,
                progress_callback=report_inbox_progress,
            )
            job = SyncJob.query.filter_by(id=job_id).first()
            if job:
                job.status = 'success'
                job.imported = imported
                job.updated = len(pages)
                job.message = f'Đồng bộ hộp thư Messenger: hoàn tất {imported} hội thoại từ {len(pages)} Page.'
                job.progress_message = job.message
                job.finished_at = datetime.utcnow()
                setting = Setting.query.filter_by(
                    organization_id=organization_id,
                    key='FACEBOOK_LAST_INBOX_SYNC_AT',
                ).first()
                timestamp = datetime.utcnow().isoformat()
                if setting:
                    setting.value = timestamp
                else:
                    db.session.add(Setting(
                        organization_id=organization_id,
                        key='FACEBOOK_LAST_INBOX_SYNC_AT',
                        value=timestamp,
                        description='Thời điểm đồng bộ hộp thư Messenger thành công gần nhất',
                    ))
                db.session.commit()
        except Exception as exc:
            logger.exception('Messenger inbox background sync failed.')
            db.session.rollback()
            job = SyncJob.query.filter_by(id=job_id).first()
            if job:
                job.status = 'error'
                job.message = f'Đồng bộ hộp thư Messenger: thất bại: {exc}'
                job.progress_message = job.message[:300]
                job.finished_at = datetime.utcnow()
                db.session.commit()




@app.route('/webhooks/facebook', methods=['GET', 'POST'])
def facebook_webhook():
    if request.method == 'GET':
        verify_token = request.args.get('hub.verify_token') or ''
        mode = request.args.get('hub.mode')
        challenge = request.args.get('hub.challenge')
        configured_tokens = [
            setting.value for setting in Setting.query.filter_by(
                key='FACEBOOK_WEBHOOK_VERIFY_TOKEN',
            ).all() if setting.value
        ]
        env_token = os.environ.get('FACEBOOK_WEBHOOK_VERIFY_TOKEN')
        if env_token:
            configured_tokens.append(env_token)
        if mode == 'subscribe' and challenge and any(
            secrets.compare_digest(verify_token, token)
            for token in configured_tokens
        ):
            return Response(challenge, status=200, mimetype='text/plain')
        return 'Forbidden', 403

    body = request.get_data(cache=True)
    signature = request.headers.get('X-Hub-Signature-256', '')
    if not signature.startswith('sha256='):
        return 'Invalid signature', 403
    try:
        payload = json.loads(body.decode('utf-8'))
    except (UnicodeDecodeError, ValueError):
        return 'Invalid JSON', 400
    if (
        not isinstance(payload, dict)
        or payload.get('object') != 'page'
        or not isinstance(payload.get('entry'), list)
    ):
        return 'Invalid webhook object', 400

    page_ids = [
        str(entry.get('id') or '')
        for entry in payload['entry'] if isinstance(entry, dict) and entry.get('id')
    ]
    page_records = FacebookInboxPage.query.filter(
        FacebookInboxPage.page_id.in_(page_ids),
    ).all() if page_ids else []
    organization_ids = {record.organization_id for record in page_records}
    if not organization_ids:
        organization_ids = {
            setting.organization_id
            for setting in Setting.query.filter_by(key='FACEBOOK_APP_SECRET').all()
            if setting.organization_id
        }
    valid_organizations = set()
    for organization_id in organization_ids:
        app_secret = get_organization_setting_value(
            'FACEBOOK_APP_SECRET', organization_id,
        )
        if not app_secret:
            continue
        expected = 'sha256=' + hmac.new(
            app_secret.encode('utf-8'), body, hashlib.sha256,
        ).hexdigest()
        if secrets.compare_digest(signature, expected):
            valid_organizations.add(organization_id)
    if not valid_organizations:
        return 'Invalid signature', 403

    pages_by_key = {
        (record.organization_id, record.page_id): {
            'id': record.page_id,
            'name': record.page_name,
        }
        for record in page_records
        if record.organization_id in valid_organizations
    }
    page_sales_assignments = {}
    for entry in payload['entry']:
        if not isinstance(entry, dict):
            continue
        page_id = str(entry.get('id') or '')
        mapped_pages = [
            (organization_id, page)
            for (organization_id, mapped_page_id), page in pages_by_key.items()
            if mapped_page_id == page_id
        ]
        if not mapped_pages:
            continue
        for organization_id, page_record in mapped_pages:
            if organization_id not in page_sales_assignments:
                page_sales_assignments[organization_id] = (
                    get_facebook_page_sales_assignments(organization_id)
                )
            for event in entry.get('messaging') or []:
                if not isinstance(event, dict):
                    continue
                if event.get('read'):
                    participant_id = str((event.get('sender') or {}).get('id') or '')
                    if participant_id:
                        conversation = FacebookInboxConversation.query.filter_by(
                            organization_id=organization_id,
                            page_id=page_id,
                            participant_id=participant_id,
                        ).first()
                        if conversation:
                            conversation.is_unread = False
                            conversation.updated_at = datetime.utcnow()
                    continue
                process_facebook_webhook_message(
                    organization_id,
                    page_record,
                    event,
                    page_sales_assignments=page_sales_assignments[organization_id],
                )
    timestamp = datetime.utcnow().isoformat()
    for organization_id in valid_organizations:
        setting = Setting.query.filter_by(
            organization_id=organization_id,
            key='FACEBOOK_LAST_WEBHOOK_AT',
        ).first()
        if setting:
            setting.value = timestamp
        else:
            db.session.add(Setting(
                organization_id=organization_id,
                key='FACEBOOK_LAST_WEBHOOK_AT',
                value=timestamp,
                description='Thời điểm nhận webhook Facebook hợp lệ gần nhất',
            ))
    db.session.commit()
    return 'EVENT_RECEIVED', 200


# ---------------------------------------------------------------------------
# Facebook sync — durable job when PostgreSQL + Redis/Celery are configured
# ---------------------------------------------------------------------------

def _run_facebook_sync(job_id=None):
    """Run one sync and save its visible state in the database."""
    try:
        with app.app_context():
            job = SyncJob.query.filter_by(id=job_id).first() if job_id else None
            organization_id = job.organization_id if job else active_organization_id()
            page_sales_assignments = get_facebook_page_sales_assignments(
                organization_id,
            )
            if job:
                g.organization_id = job.organization_id
            if job:
                job.status = 'running'
                job.started_at = datetime.utcnow()
                job.progress_current = 0
                job.progress_total = 0
                job.progress_message = 'Đang kết nối Facebook...'
                job.message = job.progress_message
                db.session.commit()

            def report_progress(page_number, page_count, scanned, page_name):
                if not job:
                    return
                job.progress_current = scanned
                job.progress_total = 0
                if page_count:
                    job.progress_message = (
                        f'Page {page_number}/{page_count}: đã quét {scanned} cuộc hội thoại'
                        + (f' ({page_name})' if page_name else '')
                    )
                else:
                    job.progress_message = 'Đang lấy danh sách Page Facebook...'
                job.message = job.progress_message
                db.session.commit()

            t0 = time.time()
            logger.info("START background Facebook sync")
            imported = 0
            updated = 0
            customer_records_seen = 0
            sync_warnings = []

            def persist_conversation(customer_record, cursor_update):
                nonlocal imported, updated, customer_records_seen
                if customer_record is not None:
                    customer_records_seen += 1
                    new_imported, new_updated = import_facebook_messages(
                        [customer_record],
                        commit=False,
                        page_sales_assignments=page_sales_assignments,
                    )
                    imported += new_imported
                    updated += new_updated
                if cursor_update:
                    save_facebook_sync_cursors(
                        [cursor_update],
                        organization_id,
                        commit=False,
                    )
                if customer_record is not None or cursor_update:
                    db.session.commit()

            def persist_page_checkpoint(page_state):
                save_facebook_page_sync_states([page_state], organization_id)

            fetch_managed_facebook_messages(
                *get_facebook_sync_limits(),
                progress_callback=report_progress,
                organization_id=organization_id,
                sync_warnings=sync_warnings,
                conversation_callback=persist_conversation,
                page_checkpoint_callback=persist_page_checkpoint,
            )
            if not customer_records_seen:
                # Still refresh the recovery copy: an empty API result must
                # never erase customers already stored in the database.
                try:
                    write_customer_snapshot()
                except Exception:
                    logger.exception('Could not write customer snapshot')
                if job:
                    job.status = 'warning'
                    if sync_warnings:
                        job.message = (
                            'Không đồng bộ được hội thoại ở một số Page: '
                            + ', '.join(sync_warnings)
                        )
                    else:
                        job.message = 'Không tìm thấy khách nào đã cung cấp SĐT trong các hội thoại được quét.'
                    job.progress_message = job.message[:300]
                    job.progress_total = job.progress_current
                    job.finished_at = datetime.utcnow()
                    db.session.commit()
                logger.info("END background Facebook sync: no customers (%.2fs)", time.time() - t0)
                return

            # A snapshot failure must not mark an already committed import as failed.
            try:
                write_customer_snapshot()
            except Exception:
                logger.exception('Could not write customer snapshot')
            if job:
                job.status = 'warning' if sync_warnings else 'success'
                job.imported = imported
                job.updated = updated
                job.message = f'Đã đồng bộ {imported} khách mới và cập nhật {updated} khách.'
                if sync_warnings:
                    job.message += '; một số Page lỗi: ' + ', '.join(sync_warnings)
                job.progress_message = job.message[:300]
                job.progress_total = max(job.progress_current, 1)
                job.progress_current = job.progress_total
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
                    job.progress_message = job.message[:300]
                    job.finished_at = datetime.utcnow()
                    db.session.commit()


def next_local_facebook_sync_time(now=None):
    vietnam_timezone = timezone(VIETNAM_UTC_OFFSET)
    if now is None:
        now = datetime.now(vietnam_timezone)
    elif now.tzinfo is None:
        now = now.replace(tzinfo=vietnam_timezone)
    else:
        now = now.astimezone(vietnam_timezone)

    for hour in (6, 12, 18):
        next_run = now.replace(
            hour=hour, minute=0, second=0, microsecond=0,
        )
        if next_run > now:
            return next_run
    return (now + timedelta(days=1)).replace(
        hour=6, minute=0, second=0, microsecond=0,
    )


def run_scheduled_facebook_sync():
    with app.app_context():
        organization_id = default_organization_id()
        if not get_facebook_token():
            logger.warning('Scheduled Facebook sync skipped: no Facebook token configured.')
            return

        active_job = find_active_sync_job(
            organization_id, SYNC_TYPE_FACEBOOK_CUSTOMERS,
        )
        if active_job:
            logger.info('Scheduled Facebook sync skipped: job %s is still active.', active_job.id)
            return

        job = SyncJob(
            id=str(uuid.uuid4()),
            organization_id=organization_id,
            sync_type=SYNC_TYPE_FACEBOOK_CUSTOMERS,
            status='queued',
            message='Đồng bộ khách hàng Facebook tự động lúc 06:00, 12:00, 18:00...',
        )
        db.session.add(job)
        db.session.commit()
        job_id = job.id

    _run_facebook_sync(job_id)


def run_scheduled_facebook_inbox_sync():
    """Run scheduled inbox sync through the same observable SyncJob flow as manual sync."""
    with app.app_context():
        organization_id = default_organization_id()
        if not get_facebook_token():
            logger.warning(
                'Scheduled Messenger inbox sync skipped: no Facebook token configured.',
            )
            return
        job = SyncJob(
            id=str(uuid.uuid4()),
            organization_id=organization_id,
            sync_type=SYNC_TYPE_MESSENGER_INBOX,
            status='queued',
            message='Đồng bộ hộp thư Messenger: chờ lịch đồng bộ tự động...',
            progress_message='Đồng bộ hộp thư Messenger: chờ lịch đồng bộ tự động...',
        )
        db.session.add(job)
        db.session.commit()
        _run_facebook_inbox_sync(job.id)
        completed_job = SyncJob.query.filter_by(id=job.id).first()
        if completed_job and completed_job.status == 'success':
            logger.info(
                'Scheduled Messenger inbox sync completed: %d conversations across %d Pages.',
                completed_job.imported or 0, completed_job.updated or 0,
            )
        elif completed_job:
            logger.error(
                'Scheduled Messenger inbox sync failed: %s',
                completed_job.message,
            )


_local_facebook_scheduler_lock = threading.Lock()
_local_facebook_scheduler_started = False


def _local_facebook_scheduler_loop():
    inbox_interval = max(
        60,
        int(os.environ.get('CRM_FACEBOOK_INBOX_SYNC_INTERVAL_SECONDS', '300')),
    )
    next_full_sync = next_local_facebook_sync_time()
    try:
        run_scheduled_facebook_inbox_sync()
    except Exception:
        logger.exception('Initial Messenger inbox sync failed.')

    while True:
        now = datetime.now(timezone(VIETNAM_UTC_OFFSET))
        if now >= next_full_sync:
            try:
                run_scheduled_facebook_sync()
            except Exception:
                logger.exception('Scheduled Facebook customer sync failed.')
            next_full_sync = next_local_facebook_sync_time(
                datetime.now(timezone(VIETNAM_UTC_OFFSET)),
            )
        try:
            run_scheduled_facebook_inbox_sync()
        except Exception:
            logger.exception('Scheduled Messenger inbox sync failed.')
        delay_to_full_sync = max(
            (
                next_full_sync
                - datetime.now(timezone(VIETNAM_UTC_OFFSET))
            ).total_seconds(),
            1,
        )
        time.sleep(min(inbox_interval, delay_to_full_sync))


_marketing_daily_scheduler_lock = threading.Lock()
_marketing_daily_scheduler_started = False


def _daily_marketing_topic_for_date(local_date):
    """Rotate through safe, useful marketing content pillars by Vietnam weekday."""
    pillars = (
        ('Kiến thức về sơn đá tự nhiên',
         'Giải thích cách lựa chọn và phối hợp vật liệu trang trí ở mức tổng quan; không tự đưa thông số kỹ thuật.'),
        ('Cảm hứng kiến trúc mặt tiền',
         'Gợi ý cách quan sát phong cách kiến trúc, ánh sáng và tổng thể màu sắc khi chọn bề mặt hoàn thiện.'),
        ('Màu sắc và phối cảnh',
         'Chia sẻ nguyên tắc phối màu hài hòa giữa tường, mái, cửa và cảnh quan; không khẳng định màu thực tế khi chưa có mẫu đối chiếu.'),
        ('Câu hỏi thường gặp',
         'Trả lời một câu hỏi phổ biến khi tìm hiểu sơn đá; nếu cần thông số, giá hoặc bảo hành thì hướng khách liên hệ để được xác nhận.'),
        ('Kinh nghiệm chuẩn bị thi công',
         'Nêu các điểm cần trao đổi với đơn vị thi công và kiểm tra bề mặt; không tự đưa quy trình hay định mức chưa được xác thực.'),
        ('Ý tưởng làm mới không gian',
         'Đưa ra ý tưởng ứng dụng vật liệu trang trí cho nhà ở, quán cà phê hoặc công trình dịch vụ mà không bịa dự án thực tế.'),
        ('Nhận diện thương hiệu',
         'Giới thiệu định hướng thẩm mỹ của sơn đá IHATA/Rosarock một cách trung thực, không tự tạo chứng nhận hay thành tích.'),
    )
    pillar, direction = pillars[local_date.weekday()]
    return (
        'Tạo nội dung hữu ích giới thiệu sơn đá tự nhiên và ứng dụng trang trí '
        'cho khách hàng IHATA/Rosarock. Trụ cột nội dung hôm nay: '
        + pillar + '. Hướng triển khai: ' + direction
        + ' Ngày nội dung: ' + local_date.strftime('%d/%m/%Y')
        + '. Chỉ dùng thông tin đã xác thực; không tự nêu giá, khuyến mãi, '
        'bảo hành, thông số hoặc công trình cụ thể. Viết tự nhiên, tránh lặp '
        'câu mở đầu và lời kêu gọi hành động sáo rỗng; kết thúc bằng lời mời '
        'khách gửi nhu cầu hoặc hình ảnh công trình để được tư vấn.'
    )


def _create_daily_marketing_draft_for_org(organization_id, local_date=None):
    """Create at most one review-only draft per org/Vietnam date across workers."""
    from sqlalchemy.exc import IntegrityError

    local_date = local_date or (datetime.utcnow() + VIETNAM_UTC_OFFSET).date()
    run = MarketingDailyDraftRun(
        organization_id=organization_id, local_date=local_date,
        status='running', message='Đang tạo bản nháp bằng Ollama cục bộ.',
    )
    db.session.add(run)
    try:
        # The unique DB constraint is the cross-process idempotency lock.
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        return False

    try:
        pages = FacebookInboxPage.query.filter_by(
            organization_id=organization_id,
        ).order_by(FacebookInboxPage.page_name).limit(7).all()
        if not pages:
            run.status = 'skipped'
            run.message = 'Chưa có Fanpage kết nối; không tạo bản nháp.'
            run.finished_at = datetime.utcnow()
            db.session.commit()
            return False

        topic = _daily_marketing_topic_for_date(local_date)
        title, body = generate_marketing_copy_with_local_ai(
            topic, [page.page_name for page in pages],
        )
        draft = MarketingContentDraft(
            organization_id=organization_id,
            title=title, topic=topic, body=body,
            target_page_ids=json.dumps([page.page_id for page in pages]),
            media_mode='hybrid', media_manifest='[]',
            status='pending_review',
        )
        db.session.add(draft)
        db.session.flush()
        # Automatically queue one local image task with each daily draft.
        # The Windows Agent remains opt-in through its own bearer token and
        # human approval is still required before publication.
        auto_brand = 'IHATA' if local_date.toordinal() % 2 == 0 else 'ROSAROCK'
        media_roots = configured_media_roots()
        media_items = scan_media_roots(media_roots, limit=500) if media_roots else []
        matching_images = [
            item for item in media_items
            if item.get('media_type') == 'image'
            and (item.get('brand') or '').upper() == auto_brand
        ]
        # Prefer product samples and construction photos, never cross-brand assets.
        matching_images.sort(key=lambda item: (
            0 if item.get('category') == 'product_sample' else 1,
            item.get('relative_path', '').lower(),
        ))
        selected_manifest = [
            {key: item.get(key) for key in (
                'name', 'relative_path', 'root_index', 'media_type',
                'brand', 'sample_code', 'category',
            )}
            for item in matching_images[:3]
        ]
        draft.media_manifest = json.dumps(selected_manifest, ensure_ascii=False)
        auto_approved = bool(
            MarketingDailyDraftSettings.query.filter_by(
                organization_id=organization_id,
            ).with_entities(MarketingDailyDraftSettings.auto_approve).scalar()
        )
        if auto_approved:
            draft.status = 'approved'
            draft.reviewed_at = datetime.utcnow()
        creative_job = CreativeAgentJob(
            organization_id=organization_id,
            draft_id=draft.id,
            brand=auto_brand,
            size=512,
            steps=20,
            reference_root_index=(selected_manifest[0].get('root_index') if selected_manifest else None),
            reference_relative_path=(selected_manifest[0].get('relative_path') if selected_manifest else None),
            status='queued',
        )
        db.session.add(creative_job)
        run.status = 'created'
        run.message = (
            'Đã tạo bản nháp chờ duyệt và tự xếp 1 tác vụ tạo ảnh '
            f'{auto_brand} vào hàng đợi Windows Agent; đã tự chọn {len(selected_manifest)} ảnh thư viện.'
            + (' Bản nháp được tự duyệt.' if auto_approved else ' Bản nháp chờ duyệt thủ công.')
        )
        run.draft_id = draft.id
        run.finished_at = datetime.utcnow()
        record_audit(
            'marketing.daily_draft_generated', 'MarketingContentDraft', draft.id,
            details={'local_date': local_date.isoformat(), 'target_page_count': len(pages)},
            organization_id=organization_id,
        )
        db.session.commit()
        return True
    except Exception as error:
        db.session.rollback()
        failed = MarketingDailyDraftRun.query.filter_by(
            organization_id=organization_id, local_date=local_date,
        ).first()
        if failed:
            failed.status = 'error'
            failed.message = str(error)[:500]
            failed.finished_at = datetime.utcnow()
            db.session.commit()
        logger.exception('Daily marketing draft generation failed for organization %s.', organization_id)
        return False


def _local_marketing_daily_scheduler_loop():
    """Opt-in daily draft scheduler; runs once after 09:00 Vietnam time."""
    while True:
        try:
            now_local = datetime.utcnow() + VIETNAM_UTC_OFFSET
            with app.app_context():
                enabled_settings = MarketingDailyDraftSettings.query.filter_by(
                    enabled=True,
                ).all()
                for settings in enabled_settings:
                    if now_local.strftime('%H:%M') >= settings.daily_time:
                        _create_daily_marketing_draft_for_org(
                            settings.organization_id, now_local.date(),
                        )
        except Exception:
            logger.exception('Daily marketing scheduler iteration failed.')
        time.sleep(60)


def start_local_marketing_daily_scheduler():
    global _marketing_daily_scheduler_started
    if os.environ.get('CRM_ENABLE_MARKETING_DAILY_SCHEDULER') != '1':
        return
    with _marketing_daily_scheduler_lock:
        if _marketing_daily_scheduler_started:
            return
        worker = threading.Thread(
            target=_local_marketing_daily_scheduler_loop,
            name='marketing-daily-draft-scheduler',
            daemon=True,
        )
        worker.start()
        _marketing_daily_scheduler_started = True


def start_local_facebook_scheduler():
    global _local_facebook_scheduler_started
    if celery is not None or os.environ.get('CRM_ENABLE_LOCAL_FACEBOOK_SCHEDULER') != '1':
        return
    with _local_facebook_scheduler_lock:
        if _local_facebook_scheduler_started:
            return
        scheduler_thread = threading.Thread(
            target=_local_facebook_scheduler_loop,
            name='facebook-sync-scheduler',
            daemon=True,
        )
        scheduler_thread.start()
        _local_facebook_scheduler_started = True


if celery:
    @celery.task(name='crmhay.facebook_inbox_sync', bind=True, autoretry_for=(Exception,), retry_backoff=True, max_retries=2)
    def facebook_inbox_sync_task(self, job_id, requested_page_id=None):
        _run_facebook_inbox_sync(job_id, requested_page_id)


if celery:
    @celery.task(name='crmhay.customer_region_scan', bind=True, autoretry_for=(Exception,), retry_backoff=True, max_retries=2)
    def customer_region_scan_task(self, job_id):
        _run_customer_region_scan(job_id)


if celery:
    @celery.task(name='crmhay.facebook_sync', bind=True, autoretry_for=(Exception,), retry_backoff=True, max_retries=3)
    def facebook_sync_task(self, job_id):
        _run_facebook_sync(job_id)


def persist_customer_region_if_blank(customer, location):
    """Write only an empty location field; preserve every existing CRM field."""
    if not customer or not location or (customer.location or '').strip():
        return False
    customer.location = normalize_location_name(location)
    return bool(customer.location)


def _run_customer_region_scan(job_id, batch_size=20, max_message_pages=5):
    """Backfill only blank Customer.location values in bounded batches."""
    with app.app_context():
        job = SyncJob.query.filter_by(id=job_id).first()
        if not job:
            return
        organization_id = job.organization_id
        job.status = 'running'
        if not job.started_at:
            job.started_at = datetime.utcnow()
        job.message = 'Đang rà soát khách hàng chưa có khu vực...'
        job.progress_message = job.message
        db.session.commit()
        cursor = CustomerRegionScanCursor.query.filter_by(
            organization_id=organization_id,
        ).first()
        if cursor is None:
            cursor = CustomerRegionScanCursor(organization_id=organization_id)
            db.session.add(cursor)
            db.session.commit()
        try:
            pages = get_facebook_inbox_pages()
            pages_by_id = {str(p.get('id')): p for p in pages if p.get('id')}
            total = Customer.query.filter(
                Customer.organization_id == organization_id,
                Customer.source == 'facebook',
                db.or_(Customer.location.is_(None), Customer.location == ''),
                Customer.conversation_id.isnot(None),
            ).count()
            scanned = int(job.progress_current or 0)
            found = int(job.imported or 0)
            skipped = int(job.updated or 0)
            job.progress_total = total
            db.session.commit()
            api_calls = 0
            api_budget = min(get_facebook_api_call_limit(), 500)
            while api_calls < api_budget:
                batch = Customer.query.filter(
                    Customer.organization_id == organization_id,
                    Customer.source == 'facebook',
                    db.or_(Customer.location.is_(None), Customer.location == ''),
                    Customer.conversation_id.isnot(None),
                    Customer.id > cursor.last_customer_id,
                ).order_by(Customer.id.asc()).limit(batch_size).all()
                if not batch:
                    break
                for customer in batch:
                    cursor.last_customer_id = customer.id
                    scanned += 1
                    inbox = FacebookInboxConversation.query.filter_by(
                        organization_id=organization_id, customer_id=customer.id,
                    ).order_by(FacebookInboxConversation.updated_at.desc()).first()
                    page = pages_by_id.get(str(inbox.page_id)) if inbox else None
                    if not inbox or not page:
                        skipped += 1
                        continue
                    token = page.get('access_token') or get_facebook_token()
                    texts = []
                    try:
                        payload = fetch_facebook_json(
                            f'{inbox.conversation_id}/messages', token,
                            {'fields': 'id,from{id,name},message,created_time', 'limit': '100'},
                        )
                        api_calls += 1
                        rows = payload.get('data') or []
                        texts.extend(
                            str(m.get('message') or '') for m in rows
                            if str((m.get('from') or {}).get('id') or '') != str(inbox.page_id)
                            and m.get('message')
                        )
                        next_url = (payload.get('paging') or {}).get('next')
                        page_count = 1
                        while next_url and page_count < max_message_pages and api_calls < api_budget:
                            payload = fetch_facebook_json(next_url, token)
                            api_calls += 1
                            rows = payload.get('data') or []
                            texts.extend(
                                str(m.get('message') or '') for m in rows
                                if str((m.get('from') or {}).get('id') or '') != str(inbox.page_id)
                                and m.get('message')
                            )
                            next_url = (payload.get('paging') or {}).get('next')
                            page_count += 1
                    except (HTTPError, URLError, ValueError, KeyError) as exc:
                        skipped += 1
                        logger.warning('Messenger history scan failed for customer %s: %s', customer.id, exc)
                        continue

                    combined_text = '\n'.join(texts)
                    location = extract_location(combined_text)
                    profile_location = ''
                    if not location and should_fetch_facebook_profiles() and customer.facebook_id and api_calls < api_budget:
                        try:
                            profile = fetch_facebook_json(
                                customer.facebook_id, token, {'fields': 'location{name}'},
                            )
                            api_calls += 1
                            value = profile.get('location') or {}
                            profile_location = value.get('name', '') if isinstance(value, dict) else (value if isinstance(value, str) else '')
                        except (HTTPError, URLError, ValueError, KeyError) as exc:
                            logger.info('Meta location unavailable for customer %s: %s', customer.id, exc)
                    if not location and profile_location:
                        location = normalize_location_name(profile_location)
                    db.session.refresh(customer)
                    if persist_customer_region_if_blank(customer, location):
                        found += 1
                    if scanned % 5 == 0:
                        job.progress_current = scanned
                        job.imported = found
                        job.updated = skipped
                        job.progress_message = f'Đã rà soát {scanned}/{total}; tìm được khu vực {found}; bỏ qua {skipped}.'
                        job.message = job.progress_message
                        db.session.commit()
                    if api_calls >= api_budget:
                        break
                cursor.updated_at = datetime.utcnow()
                db.session.commit()

            remaining_after_cursor = Customer.query.filter(
                Customer.organization_id == organization_id,
                Customer.source == 'facebook',
                db.or_(Customer.location.is_(None), Customer.location == ''),
                Customer.conversation_id.isnot(None),
                Customer.id > cursor.last_customer_id,
            ).count()
            remaining_total = Customer.query.filter(
                Customer.organization_id == organization_id,
                Customer.source == 'facebook',
                db.or_(Customer.location.is_(None), Customer.location == ''),
                Customer.conversation_id.isnot(None),
            ).count()
            job.progress_current = scanned
            job.progress_total = scanned + remaining_after_cursor
            job.imported = found
            job.updated = skipped
            if remaining_after_cursor:
                job.status = 'running'
                job.message = f'Đã rà soát {scanned}; cập nhật khu vực {found}; bỏ qua {skipped}. Đang tự động chuyển sang đợt tiếp theo; còn {remaining_after_cursor} khách.'
                job.progress_message = job.message[:300]
                db.session.commit()
                if celery:
                    customer_region_scan_task.apply_async(args=[job_id], countdown=30)
                else:
                    continuation = threading.Timer(
                        30, _run_customer_region_scan, args=(job_id,),
                    )
                    continuation.daemon = True
                    continuation.start()
                return
            job.status = 'warning' if remaining_total or skipped else 'success'
            job.message = f'Đã hoàn tất lượt quét {scanned} khách; cập nhật khu vực {found}; bỏ qua {skipped}; còn {remaining_total} khách chưa có khu vực (có thể thiếu lịch sử hoặc không truy cập được).'
            job.progress_message = job.message[:300]
            job.finished_at = datetime.utcnow()
            db.session.commit()
        except Exception as exc:
            db.session.rollback()
            job = SyncJob.query.filter_by(id=job_id).first()
            if job:
                job.status = 'error'
                job.message = f'Quét khu vực khách hàng thất bại: {exc}'
                job.progress_message = job.message[:300]
                job.finished_at = datetime.utcnow()
                db.session.commit()
            logger.exception('Customer region backfill failed.')


def should_restart_customer_region_scan(pending_after_cursor, pending_anywhere):
    """Retry a completed pass only when skipped customers still lack a region."""
    return pending_after_cursor == 0 and pending_anywhere > 0


def start_customer_region_scan(organization_id):
    if not get_facebook_token():
        return None, False
    active_job = find_active_sync_job(
        organization_id, SYNC_TYPE_CUSTOMER_REGION_SCAN,
    )
    if active_job:
        return active_job, False
    cursor = CustomerRegionScanCursor.query.filter_by(organization_id=organization_id).first()
    if cursor is None:
        cursor = CustomerRegionScanCursor(organization_id=organization_id)
        db.session.add(cursor)
    else:
        pending_after_cursor = Customer.query.filter(
            Customer.organization_id == organization_id,
            Customer.source == 'facebook',
            db.or_(Customer.location.is_(None), Customer.location == ''),
            Customer.conversation_id.isnot(None),
            Customer.id > cursor.last_customer_id,
        ).count()
        pending_anywhere = Customer.query.filter(
            Customer.organization_id == organization_id,
            Customer.source == 'facebook',
            db.or_(Customer.location.is_(None), Customer.location == ''),
            Customer.conversation_id.isnot(None),
        ).count()
        if should_restart_customer_region_scan(pending_after_cursor, pending_anywhere):
            # Start another pass only for customers skipped or temporarily unavailable.
            cursor.last_customer_id = 0
        cursor.updated_at = datetime.utcnow()
    job = SyncJob(
        id=str(uuid.uuid4()), organization_id=organization_id,
        sync_type=SYNC_TYPE_CUSTOMER_REGION_SCAN,
        status='queued', message='Đang xếp hàng rà soát khu vực khách hàng...',
    )
    db.session.add(job)
    db.session.commit()
    if celery:
        customer_region_scan_task.delay(job.id)
    else:
        threading.Thread(target=_run_customer_region_scan, args=(job.id,), daemon=True).start()
    return job, True


@app.route('/customers/scan-regions', methods=['POST'])
def scan_customer_regions():
    job, started = start_customer_region_scan(active_organization_id())
    if not job:
        flash('Chưa cấu hình token Facebook hợp lệ.', 'danger')
        return redirect(url_for('customers'))
    flash(
        'Đã bắt đầu rà soát khu vực khách hàng cũ.' if started
        else 'Đang có tác vụ Facebook chạy. Vui lòng chờ hoàn tất.',
        'success' if started else 'info',
    )
    return redirect(url_for('customers', sync_job=job.id))


def start_facebook_customer_sync(organization_id):
    if not get_facebook_token():
        return None, False
    active_job = find_active_sync_job(
        organization_id, SYNC_TYPE_FACEBOOK_CUSTOMERS,
    )
    if active_job:
        return active_job, False

    job = SyncJob(
        id=str(uuid.uuid4()),
        organization_id=organization_id,
        sync_type=SYNC_TYPE_FACEBOOK_CUSTOMERS,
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
    return job, True


@app.route('/customers/sync-facebook', methods=['POST'])
def sync_facebook_customers():
    job, started = start_facebook_customer_sync(active_organization_id())
    if not job:
        flash('Chưa cấu hình token Facebook hợp lệ. Thêm FACEBOOK_PAGE_ACCESS_TOKEN hoặc FACEBOOK_SYSTEM_USER_ACCESS_TOKEN.', 'danger')
        return redirect(url_for('customers'))
    if not started:
        flash('Đang có một tác vụ đồng bộ Facebook. Vui lòng chờ hoàn tất.', 'info')
        return redirect(url_for('customers', sync_job=job.id))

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
            'progress_current': job.progress_current or 0,
            'progress_total': job.progress_total or 0,
            'progress_message': job.progress_message or job.message or '',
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


def api_admin_required(view):
    @api_login_required
    @wraps(view)
    def wrapped(*args, **kwargs):
        if api_current_user().role != 'admin':
            return {'error': 'Chỉ Admin mới được thực hiện thao tác này.'}, 403
        return view(*args, **kwargs)
    return wrapped


def api_current_user():
    return getattr(request, '_api_user', None)


def api_current_organization_id():
    user = api_current_user()
    return user.organization_id or default_organization_id()


def api_visible_customer_query():
    user = api_current_user()
    organization_id = api_current_organization_id()
    query = Customer.query.filter(Customer.organization_id == organization_id)
    if not organization_id:
        query = query.filter(db.false())
    if user.role != 'admin':
        query = query.filter(Customer.assigned_user_id == user.id)
    return query


def api_visible_order_query():
    return Order.query.join(Customer).filter(
        Order.organization_id == api_current_organization_id(),
        Customer.id.in_(
            api_visible_customer_query().with_entities(Customer.id),
        ),
    )


def parse_api_datetime(value, label):
    if not isinstance(value, str) or not value.strip() or len(value) > 40:
        raise ValueError(f'{label} không hợp lệ.')
    try:
        parsed = datetime.fromisoformat(value.strip().replace('Z', '+00:00'))
    except ValueError as error:
        raise ValueError(f'{label} không hợp lệ.') from error
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return parsed


def api_find_customer_for_order_phone(phone):
    organization_id = api_current_organization_id()
    _, phone_variants = normalize_order_phone(phone)
    if not organization_id or not phone_variants:
        return None
    matches = Customer.query.filter(
        Customer.organization_id == organization_id,
        normalized_customer_phone_expression().in_(phone_variants),
    ).order_by(Customer.id).all()
    if len(matches) > 1:
        raise ValueError(
            'Có nhiều hồ sơ dùng số điện thoại này; vui lòng nhờ quản trị viên kiểm tra.',
        )
    if matches and not api_visible_customer_query().filter(
        Customer.id == matches[0].id,
    ).first():
        raise ValueError(
            'Không thể tự động ghép hồ sơ theo số điện thoại này; vui lòng nhờ quản trị viên kiểm tra.',
        )
    return matches[0] if matches else None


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
        'assigned_user_name': (
            c.assigned_user.full_name or c.assigned_user.username
            if c.assigned_user else None
        ),
    }


def serialize_customer_activity(activity):
    return {
        'id': activity.id,
        'type': activity.activity_type,
        'channel': activity.channel,
        'note': activity.note or '',
        'status': activity.status,
        'started_at': activity.started_at.isoformat() if activity.started_at else None,
        'ended_at': activity.ended_at.isoformat() if activity.ended_at else None,
        'duration_seconds': activity.duration_seconds,
        'created_at': activity.created_at.isoformat() if activity.created_at else None,
    }


def serialize_customer_message(message):
    return {
        'id': message.id,
        'channel': message.channel,
        'sender_type': message.sender_type,
        'message': message.message,
        'sent_at': message.sent_at.isoformat() if message.sent_at else None,
    }


def serialize_order(o):
    return {
        'id': o.id, 'code': o.code, 'total_amount': o.total_amount,
        'deposit_amount': o.deposit_amount or 0,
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


@app.route('/api/mobile/version')
def api_mobile_version():
    version = (os.environ.get('CRM_MOBILE_VERSION') or '').strip() or '1.5.2'
    download_url = (os.environ.get('CRM_MOBILE_DOWNLOAD_URL') or '').strip()
    if download_url:
        try:
            parsed_url = urlsplit(download_url)
            valid_download_url = (
                parsed_url.scheme == 'https'
                and bool(parsed_url.hostname)
                and not parsed_url.username
                and not parsed_url.password
            )
        except ValueError:
            valid_download_url = False
        if not valid_download_url:
            logger.error('CRM_MOBILE_DOWNLOAD_URL must be an HTTPS URL.')
            return {'error': 'Đường dẫn tải ứng dụng mobile chưa được cấu hình hợp lệ.'}, 500
    return {
        'version': version,
        'download_url': download_url or None,
    }


@app.route('/api/login', methods=['POST'])
def api_login():
    data = request.get_json(silent=True) or {}
    username = (data.get('username') or '').strip().lower()
    password = data.get('password') or ''
    ip_address = request.remote_addr or 'unknown'
    if login_is_locked(username, ip_address):
        return {'error': 'Đăng nhập tạm khóa do thử sai quá nhiều lần.'}, 429
    user = User.query.filter_by(username=username, is_active=True).first()
    if not user or not check_password_hash(user.password_hash, password):
        throttle = record_failed_login(username, ip_address)
        if throttle.locked_until and throttle.locked_until > datetime.utcnow():
            return {'error': 'Đăng nhập tạm khóa do thử sai quá nhiều lần.'}, 429
        return {'error': 'Tên đăng nhập hoặc mật khẩu không đúng.'}, 401
    clear_failed_logins(username, ip_address)
    token_str = secrets.token_urlsafe(48)
    db.session.add(ApiToken(token=token_str, user_id=user.id))
    user.last_login_at = datetime.utcnow()
    db.session.commit()
    return {
        'token': token_str,
        'user': {
            'id': user.id,
            'username': user.username,
            'full_name': user.full_name,
            'role': user.role,
        },
    }


@app.route('/api/logout', methods=['POST'])
@api_login_required
def api_logout():
    auth = request.headers.get('Authorization', '')[7:]
    ApiToken.query.filter_by(token=auth).delete()
    db.session.commit()
    return {'ok': True}


@app.route('/api/profile')
@api_login_required
def api_profile():
    user = api_current_user()
    return {
        'user': {
            'id': user.id,
            'username': user.username,
            'full_name': user.full_name,
            'role': user.role,
        },
    }


@app.route('/api/admin/users')
@api_admin_required
def api_admin_users():
    users = User.query.filter_by(
        organization_id=api_current_organization_id(),
        role='sales',
        is_active=True,
    ).order_by(User.username).all()
    return {
        'users': [
            {
                'id': user.id,
                'username': user.username,
                'full_name': user.full_name,
                'is_active': user.is_active,
            }
            for user in users
        ],
    }


@app.route('/api/admin/customers/<int:c_id>/assign', methods=['PATCH'])
@api_admin_required
def api_admin_assign_customer(c_id):
    customer = api_visible_customer_query().filter(Customer.id == c_id).first()
    if not customer:
        return {'error': 'Không tìm thấy khách hàng.'}, 404
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or 'assigned_user_id' not in data:
        return {'error': 'Thông tin phân công không hợp lệ.'}, 400
    raw_user_id = data['assigned_user_id']
    if raw_user_id is None or raw_user_id == '':
        sales_user = None
    else:
        if isinstance(raw_user_id, bool):
            return {'error': 'Tài khoản Sales không hợp lệ.'}, 400
        try:
            user_id = int(raw_user_id)
        except (TypeError, ValueError):
            return {'error': 'Tài khoản Sales không hợp lệ.'}, 400
        if str(user_id) != str(raw_user_id).strip() or user_id < 1:
            return {'error': 'Tài khoản Sales không hợp lệ.'}, 400
        sales_user = User.query.filter_by(
            id=user_id,
            organization_id=api_current_organization_id(),
            role='sales',
            is_active=True,
        ).first()
        if not sales_user:
            return {'error': 'Tài khoản Sales không hợp lệ hoặc đã bị khóa.'}, 400
    customer.assigned_user_id = sales_user.id if sales_user else None
    customer.auto_assigned_page_id = None
    record_audit(
        'customer.assign',
        'Customer',
        customer.id,
        {'assigned_user_id': sales_user.id if sales_user else None},
        organization_id=api_current_organization_id(),
        actor_user_id=api_current_user().id,
    )
    db.session.commit()
    return {'customer': serialize_customer(customer)}


@app.route('/api/admin/sync-facebook', methods=['POST'])
@api_admin_required
def api_admin_sync_facebook():
    job, started = start_facebook_customer_sync(api_current_organization_id())
    if not job:
        return {
            'error': (
                'Chưa cấu hình token Facebook hợp lệ. Thêm '
                'FACEBOOK_PAGE_ACCESS_TOKEN hoặc '
                'FACEBOOK_SYSTEM_USER_ACCESS_TOKEN.'
            ),
        }, 503
    return {
        'job_id': job.id,
        'message': (
            'Đã bắt đầu đồng bộ Facebook.'
            if started else 'Đang có một tác vụ đồng bộ Facebook.'
        ),
    }, 202


@app.route('/api/dashboard')
@api_login_required
def api_dashboard():
    organization_id = api_current_organization_id()
    now = datetime.utcnow()
    month_start = datetime(now.year, now.month, 1)
    cq = api_visible_customer_query()
    oq = Order.query.join(Customer).filter(
        Order.organization_id == organization_id,
        Customer.id.in_(cq.with_entities(Customer.id)),
    )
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
    organization_id = api_current_organization_id()
    orders_list = Order.query.filter_by(
        customer_id=c.id,
        organization_id=organization_id,
    ).order_by(Order.created_at.desc()).all()
    activities = CustomerActivity.query.filter_by(
        customer_id=c.id,
        organization_id=organization_id,
    ).order_by(CustomerActivity.created_at.desc()).limit(50).all()
    message_logs = MessageLog.query.filter_by(
        customer_id=c.id,
    ).filter(
        db.or_(
            MessageLog.organization_id == organization_id,
            MessageLog.organization_id.is_(None),
        ),
    ).order_by(MessageLog.sent_at.desc()).limit(100).all()
    facebook_messages = FacebookInboxMessage.query.join(
        FacebookInboxConversation,
        FacebookInboxMessage.inbox_conversation_id == FacebookInboxConversation.id,
    ).filter(
        FacebookInboxMessage.organization_id == organization_id,
        FacebookInboxConversation.organization_id == organization_id,
        FacebookInboxConversation.customer_id == c.id,
    ).order_by(
        FacebookInboxMessage.created_at.desc(),
    ).limit(100).all()
    facebook_external_ids = {
        message.external_message_id
        for message in facebook_messages
        if message.external_message_id
    }
    recent_messages = [
        (message.sent_at, serialize_customer_message(message))
        for message in message_logs
        if not (
            message.channel == 'facebook'
            and message.external_message_id in facebook_external_ids
        )
    ]
    recent_messages.extend(
        (
            message.created_at,
            {
                'id': f'facebook-{message.id}',
                'channel': 'facebook',
                'sender_type': (
                    'sales' if message.direction == 'outgoing' else 'customer'
                ),
                'message': message.message_text or '',
                'sent_at': message.created_at.isoformat(),
            },
        )
        for message in facebook_messages
    )
    recent_messages.sort(key=lambda item: item[0])
    return {
        'customer': serialize_customer(c),
        'orders': [serialize_order(order) for order in orders_list],
        'activities': [serialize_customer_activity(item) for item in activities],
        'messages': [item[1] for item in recent_messages[-50:]],
    }


@app.route('/api/customers/<int:c_id>/activities', methods=['POST'])
@api_login_required
def api_create_customer_activity(c_id):
    customer = api_visible_customer_query().filter(Customer.id == c_id).first()
    if not customer:
        return {'error': 'Không tìm thấy khách hàng.'}, 404
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return {'error': 'Thông tin hoạt động không hợp lệ.'}, 400
    activity_type = data.get('type')
    channel = data.get('channel')
    if not isinstance(activity_type, str) or activity_type not in {'call', 'message'}:
        return {'error': 'Loại hoạt động không hợp lệ.'}, 400
    allowed_channels = {'phone'} if activity_type == 'call' else {'crm'}
    if not isinstance(channel, str) or channel not in allowed_channels:
        return {'error': 'Kênh hoạt động không hợp lệ.'}, 400
    note = data.get('note', '')
    if note is None:
        note = ''
    if not isinstance(note, str) or len(note) > 5000:
        return {'error': 'Ghi chú vượt quá độ dài cho phép.'}, 400
    status = data.get(
        'status',
        'initiated' if activity_type == 'call' else 'completed',
    )
    if (
        not isinstance(status, str)
        or status not in {'initiated', 'completed', 'missed', 'rejected'}
    ):
        return {'error': 'Trạng thái hoạt động không hợp lệ.'}, 400
    if activity_type == 'message' and status != 'completed':
        return {'error': 'Hoạt động ghi chú phải ở trạng thái hoàn tất.'}, 400
    started_at = datetime.utcnow()
    if 'started_at' in data:
        try:
            started_at = parse_api_datetime(data['started_at'], 'Thời gian bắt đầu')
        except ValueError as error:
            return {'error': str(error)}, 400
    ended_at = None
    if data.get('ended_at') is not None:
        try:
            ended_at = parse_api_datetime(data['ended_at'], 'Thời gian kết thúc')
        except ValueError as error:
            return {'error': str(error)}, 400
    duration_seconds = data.get('duration_seconds')
    if duration_seconds is not None and (
        isinstance(duration_seconds, bool)
        or not isinstance(duration_seconds, int)
        or duration_seconds < 0
        or duration_seconds > 604800
    ):
        return {'error': 'Thời lượng cuộc gọi không hợp lệ.'}, 400
    if ended_at and ended_at < started_at:
        return {'error': 'Thời gian kết thúc không thể trước thời gian bắt đầu.'}, 400

    activity = CustomerActivity(
        organization_id=api_current_organization_id(),
        customer_id=customer.id,
        user_id=api_current_user().id,
        activity_type=activity_type,
        channel=channel,
        note=note.strip() or None,
        status=status,
        started_at=started_at,
        ended_at=ended_at,
        duration_seconds=duration_seconds,
    )
    db.session.add(activity)
    db.session.commit()
    return {'activity': serialize_customer_activity(activity)}, 201


@app.route(
    '/api/customers/<int:c_id>/activities/<int:activity_id>',
    methods=['PATCH'],
)
@api_login_required
def api_update_customer_activity(c_id, activity_id):
    customer = api_visible_customer_query().filter(Customer.id == c_id).first()
    if not customer:
        return {'error': 'Không tìm thấy khách hàng.'}, 404
    activity = CustomerActivity.query.filter_by(
        id=activity_id,
        customer_id=customer.id,
        organization_id=api_current_organization_id(),
    ).first()
    if not activity:
        return {'error': 'Không tìm thấy hoạt động.'}, 404
    if (
        api_current_user().role != 'admin'
        and activity.user_id != api_current_user().id
    ):
        return {'error': 'Bạn không có quyền cập nhật hoạt động này.'}, 403
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not data:
        return {'error': 'Thông tin cập nhật không hợp lệ.'}, 400
    unknown_fields = set(data) - {
        'status', 'note', 'started_at', 'ended_at', 'duration_seconds',
    }
    if unknown_fields:
        return {'error': 'Có trường hoạt động không được hỗ trợ để cập nhật.'}, 400
    if (
        activity.activity_type != 'call'
        and {'started_at', 'ended_at', 'duration_seconds'}.intersection(data)
    ):
        return {'error': 'Chỉ cuộc gọi mới có thời gian và thời lượng.'}, 400
    if 'status' in data:
        if (
            not isinstance(data['status'], str)
            or data['status'] not in {
                'initiated', 'completed', 'missed', 'rejected',
            }
        ):
            return {'error': 'Trạng thái hoạt động không hợp lệ.'}, 400
        if (
            activity.activity_type == 'message'
            and data['status'] != 'completed'
        ):
            return {'error': 'Hoạt động ghi chú phải ở trạng thái hoàn tất.'}, 400
        activity.status = data['status']
    if 'note' in data:
        note = data['note']
        if not isinstance(note, str) or len(note) > 5000:
            return {'error': 'Ghi chú vượt quá độ dài cho phép.'}, 400
        activity.note = note.strip() or None
    for field in ('started_at', 'ended_at'):
        if field in data:
            value = data[field]
            if field == 'ended_at' and value is None:
                setattr(activity, field, None)
                continue
            try:
                setattr(
                    activity,
                    field,
                    parse_api_datetime(value, 'Thời gian bắt đầu' if field == 'started_at' else 'Thời gian kết thúc'),
                )
            except ValueError as error:
                return {'error': str(error)}, 400
    if 'duration_seconds' in data:
        duration_seconds = data['duration_seconds']
        if duration_seconds is not None and (
            isinstance(duration_seconds, bool)
            or not isinstance(duration_seconds, int)
            or duration_seconds < 0
            or duration_seconds > 604800
        ):
            return {'error': 'Thời lượng cuộc gọi không hợp lệ.'}, 400
        activity.duration_seconds = duration_seconds
    if activity.ended_at and activity.ended_at < activity.started_at:
        return {'error': 'Thời gian kết thúc không thể trước thời gian bắt đầu.'}, 400
    db.session.commit()
    return {'activity': serialize_customer_activity(activity)}


@app.route('/api/customers/<int:c_id>/messages', methods=['POST'])
@api_login_required
def api_send_customer_message(c_id):
    customer = api_visible_customer_query().filter(Customer.id == c_id).first()
    if not customer:
        return {'error': 'Không tìm thấy khách hàng.'}, 404
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return {'error': 'Thông tin tin nhắn không hợp lệ.'}, 400
    channel = data.get('channel')
    message_text = data.get('message')
    if not isinstance(channel, str) or channel not in {'facebook', 'zalo'}:
        return {'error': 'Kênh gửi tin không hợp lệ.'}, 400
    if not isinstance(message_text, str) or not message_text.strip():
        return {'error': 'Nội dung tin nhắn không được để trống.'}, 400
    message_text = message_text.strip()
    if len(message_text) > 2000:
        return {'error': 'Tin nhắn không được vượt quá 2.000 ký tự.'}, 400

    actor = api_current_user()
    if channel == 'facebook':
        conversation = FacebookInboxConversation.query.filter_by(
            organization_id=api_current_organization_id(),
            customer_id=customer.id,
        ).order_by(
            FacebookInboxConversation.updated_at.desc(),
        ).first()
        if not conversation:
            return {'error': 'Khách hàng chưa có hội thoại Facebook được đồng bộ.'}, 409
        return send_facebook_inbox_text(
            conversation,
            message_text,
            actor_user_id=actor.id,
        )

    external_message_id = send_zalo_message(customer, message_text)
    if not external_message_id:
        return {'error': 'Không gửi được tin nhắn qua Zalo.'}, 502
    external_message_id = str(external_message_id)
    if external_message_id.startswith('mock-zalo-'):
        return {
            'error': 'Zalo OA chưa được cấu hình; tin nhắn chưa được gửi.',
        }, 503
    if external_message_id.startswith('failed-zalo-'):
        return {'error': 'Không gửi được tin nhắn qua Zalo.'}, 502
    now = datetime.utcnow()
    db.session.add(MessageLog(
        organization_id=api_current_organization_id(),
        customer_id=customer.id,
        sender_type='sales',
        channel='zalo',
        message=message_text,
        external_message_id=external_message_id,
        sent_at=now,
    ))
    customer.last_message_date = now
    customer.message_excerpt = message_text[:500]
    record_audit(
        'customer.message_sent',
        'Customer',
        customer.id,
        {'channel': 'zalo'},
        organization_id=api_current_organization_id(),
        actor_user_id=actor.id,
    )
    db.session.commit()
    return {
        'message': {
            'channel': 'zalo',
            'sender_type': 'sales',
            'message': message_text,
            'sent_at': now.isoformat(),
        },
        'mocked': False,
    }, 201


@app.route('/api/customers/<int:c_id>', methods=['PUT'])
@api_login_required
def api_update_customer(c_id):
    c = api_visible_customer_query().filter(Customer.id == c_id).first()
    if not c:
        return {'error': 'Không tìm thấy khách hàng.'}, 404
    data = request.get_json(silent=True) or {}
    previous_profile = customer_profile_snapshot(c, include_notes=True)
    for field in ('name', 'phone', 'email', 'notes', 'location', 'tags', 'facebook_id'):
        if field in data:
            setattr(c, field, data[field])
    notify_customer_profile_update(c, previous_profile, include_notes=True)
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
    organization_id = api_current_organization_id()
    if not organization_id:
        return {'error': 'Tài khoản chưa thuộc tổ chức CRM hợp lệ.'}, 403
    c = Customer(
        organization_id=organization_id,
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
    db.session.flush()
    add_customer_notification(
        c,
        'customer_created',
        'Có khách hàng mới',
        f'{c.name} vừa được thêm vào CRM.',
    )
    db.session.commit()
    return {'customer': serialize_customer(c)}, 201


@app.route('/api/orders')
@api_login_required
def api_orders():
    query = api_visible_order_query()
    status = request.args.get('status', '').strip()
    if status:
        query = query.filter(Order.status == status)
    items = query.order_by(Order.created_at.desc()).limit(200).all()
    return {'orders': [serialize_order(o) for o in items]}


@app.route('/api/orders/<int:order_id>', methods=['PUT'])
@api_login_required
def api_update_order(order_id):
    order = api_visible_order_query().filter(Order.id == order_id).first()
    if not order:
        return {'error': 'Không tìm thấy đơn hàng.'}, 404
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not data:
        return {'error': 'Thông tin cập nhật đơn hàng không hợp lệ.'}, 400
    unknown_fields = set(data) - {'note'}
    if unknown_fields:
        return {'error': 'Có trường đơn hàng không được hỗ trợ để cập nhật.'}, 400
    note = data.get('note')
    if not isinstance(note, str) or len(note) > 5000:
        return {'error': 'Ghi chú đơn hàng vượt quá độ dài cho phép.'}, 400
    order.note = note.strip()
    record_audit(
        'order.update',
        'Order',
        order.id,
        {'fields': ['note']},
        organization_id=api_current_organization_id(),
        actor_user_id=api_current_user().id,
    )
    db.session.commit()
    return {'order': serialize_order(order)}


@app.route('/api/orders/<int:order_id>', methods=['DELETE'])
@api_login_required
def api_delete_order(order_id):
    order = api_visible_order_query().filter(Order.id == order_id).first()
    if not order:
        return {'error': 'Không tìm thấy đơn hàng.'}, 404
    if order.payment:
        return {
            'error': (
                'Không thể xóa đơn có lịch sử thanh toán; '
                'hãy giữ lại để đối soát.'
            ),
        }, 409
    order_id = order.id
    order_code = order.code
    customer_id = order.customer_id
    record_audit(
        'order.delete',
        'Order',
        order_id,
        {'order_code': order_code},
        organization_id=api_current_organization_id(),
        actor_user_id=api_current_user().id,
    )
    db.session.delete(order)
    db.session.commit()
    update_customer_points(customer_id)
    return {'ok': True}


@app.route('/api/orders/<int:order_id>/production', methods=['POST'])
@api_login_required
def api_send_order_to_production(order_id):
    order = api_visible_order_query().filter(Order.id == order_id).first()
    if not order:
        return {'error': 'Không tìm thấy đơn hàng.'}, 404
    order.production_sent_at = datetime.utcnow()
    order.status = 'Đã gửi sản xuất'
    message = production_order_message(order)
    record_audit(
        'order.send_to_production',
        'Order',
        order.id,
        {'item_count': len(order.items)},
        organization_id=api_current_organization_id(),
        actor_user_id=api_current_user().id,
    )
    db.session.commit()
    return {
        'message': message,
        'zalo_url': 'https://zalo.me',
        'order': serialize_order(order),
    }


@app.route('/api/orders', methods=['POST'])
@api_login_required
def api_create_order():
    data = request.get_json(silent=True) or {}
    customer_id = data.get('customer_id')
    organization_id = api_current_organization_id()
    if not organization_id:
        return {'error': 'Tài khoản chưa thuộc tổ chức CRM hợp lệ.'}, 403
    direct_customer_values = None
    if customer_id:
        c = api_visible_customer_query().filter(Customer.id == customer_id).first()
        if not c:
            return {'error': 'Khách hàng không hợp lệ.'}, 400
    else:
        customer_name = str(data.get('customer_name') or '').strip()
        raw_phone = str(data.get('phone') or '').strip()
        customer_phone = sanitize_customer_phone(raw_phone)
        customer_email = str(data.get('customer_email') or '').strip()
        if not customer_name:
            return {'error': 'Tên khách hàng là bắt buộc.'}, 400
        if len(customer_name) > 200 or len(customer_email) > 200 or len(customer_phone) > 50:
            return {'error': 'Tên, số điện thoại hoặc email vượt quá độ dài cho phép.'}, 400
        if raw_phone and not customer_phone and is_configured_hotline_number(raw_phone):
            return {'error': 'Vui lòng nhập số điện thoại của khách, không dùng hotline công ty.'}, 400
        if customer_phone and not normalize_order_phone(customer_phone)[0]:
            return {'error': 'Số điện thoại khách hàng không hợp lệ.'}, 400
        direct_customer_values = {
            'name': customer_name,
            'phone': customer_phone,
            'email': customer_email,
        }
        try:
            c = api_find_customer_for_order_phone(customer_phone)
        except ValueError as error:
            return {'error': str(error)}, 409

    raw_items = data.get('items', [])
    if not isinstance(raw_items, list) or not raw_items:
        return {'error': 'Cần ít nhất một sản phẩm.'}, 400
    items = []
    for ri in raw_items:
        if not isinstance(ri, dict):
            return {'error': 'Thông tin sản phẩm không hợp lệ.'}, 400
        try:
            product_code = str(ri.get('product_code') or '').strip()
            product_name = str(ri.get('product_name') or '').strip()
            unit = str(ri.get('unit') or '').strip()
            if not product_name:
                return {'error': 'Tên sản phẩm là bắt buộc.'}, 400
            if len(product_code) > 100 or len(product_name) > 300 or len(unit) > 50:
                return {'error': 'Mã hàng, tên sản phẩm hoặc đơn vị tính quá dài.'}, 400
            item = OrderItem(
                product_code=product_code,
                product_name=product_name,
                unit=unit,
                quantity=parse_order_number(ri.get('quantity'), 'Số lượng'),
                unit_price=parse_vnd_amount(ri.get('unit_price'), 'Đơn giá'),
            )
        except ValueError as error:
            return {'error': str(error)}, 400
        items.append(item)
    try:
        discount = parse_vnd_amount(data.get('discount_amount'), 'Chiết khấu')
        vat = parse_vnd_amount(data.get('vat_amount'), 'VAT')
        deposit_amount = parse_vnd_amount(
            data.get('deposit_amount'), 'Tiền đặt cọc',
        )
        paid_amount = parse_vnd_amount(
            data.get('paid_amount'), 'Số tiền đã thu',
        )
    except ValueError as error:
        return {'error': str(error)}, 400
    except TypeError:
        return {'error': 'Chiết khấu, VAT hoặc số tiền đã thu không hợp lệ.'}, 400
    status = data.get('status') or 'Mới'
    if status not in ORDER_STATUSES:
        return {'error': 'Trạng thái đơn hàng không hợp lệ.'}, 400
    try:
        total = calculate_order_total(items, discount, vat)
        if deposit_amount > total:
            raise ValueError('Tiền đặt cọc không được lớn hơn tổng tiền đơn.')
    except ValueError as error:
        return {'error': str(error)}, 400
    api_user = api_current_user()
    if c is None:
        customer_location = str(data.get('customer_location') or '').strip()
        c = Customer(
            organization_id=organization_id,
            name=direct_customer_values['name'],
            phone=direct_customer_values['phone'] or None,
            email=direct_customer_values['email'] or None,
            location=customer_location or None,
            assigned_user_id=api_user.id if api_user.role == 'sales' else None,
        )
        db.session.add(c)
        db.session.flush()
        add_customer_notification(
            c,
            'customer_created',
            'Có khách hàng mới',
            f'{c.name} vừa được thêm vào CRM.',
        )
    elif direct_customer_values:
        previous_profile = customer_profile_snapshot(c)
        profile_updates = {
            'name': direct_customer_values['name'],
            'phone': direct_customer_values['phone'],
            'email': direct_customer_values['email'],
        }
        location = str(
            data.get('delivery_address') or data.get('customer_location') or '',
        ).strip()
        if location:
            profile_updates['location'] = location
        for field, value in profile_updates.items():
            if value and getattr(c, field) != value:
                setattr(c, field, value)
        notify_customer_profile_update(c, previous_profile)

    order = Order(
        organization_id=organization_id,
        customer_id=c.id,
        code=f"DH{datetime.utcnow():%Y%m%d%H%M%S%f}{c.id}",
        total_amount=total,
        status=status,
        note=str(data.get('note') or '').strip(),
        delivery_address=str(data.get('delivery_address') or '').strip(),
        payment_details=str(data.get('payment_details') or '').strip(),
        discount_amount=discount, vat_amount=vat,
        deposit_amount=deposit_amount,
        paid_amount=paid_amount,
        sales_user_id=(
            api_user.id if api_user.role == 'sales' else c.assigned_user_id
        ),
    )
    db.session.add(order)
    order.items.extend(items)
    db.session.flush()
    snapshot_order_item_costs(order)
    add_payment_notification(order, 0, paid_amount)
    record_audit(
        'order.create',
        'Order',
        order.id,
        {'customer_id': c.id, 'total_amount': total, 'source': 'mobile_api'},
        organization_id=organization_id,
        actor_user_id=api_user.id,
    )
    db.session.commit()
    update_customer_points(c.id)
    return {'order': serialize_order(order)}, 201


if __name__ == '__main__':
    init_db()
    app.run(debug=True)
else:
    init_db()
    start_local_facebook_scheduler()
    start_local_marketing_daily_scheduler()
