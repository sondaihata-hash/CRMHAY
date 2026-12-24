import uuid
import json
from datetime import datetime, timedelta

from sqlalchemy import create_engine, inspect, text

from app import Customer, User, app, db
from auth_helpers import csrf_token, login_admin
from werkzeug.security import check_password_hash, generate_password_hash


def test_admin_can_create_and_rename_sales_with_display_name():
    suffix = uuid.uuid4().hex
    username = f'sales_{suffix}'
    client = login_admin(app.test_client())
    token = csrf_token(client, '/admin/users')
    try:
        page = client.get('/admin/users')
        assert page.status_code == 200
        assert 'name="full_name"' in page.get_data(as_text=True)
        assert 'Tên đăng nhập' in page.get_data(as_text=True)

        created = client.post(
            '/admin/users/add',
            data={
                '_csrf_token': token,
                'full_name': 'Nguyễn Thị Lan',
                'username': username,
                'password': 'SalesPass123!',
            },
        )
        assert created.status_code == 302
        with app.app_context():
            sales = User.query.filter_by(username=username).one()
            sales_id = sales.id
            assert sales.full_name == 'Nguyễn Thị Lan'

        updated = client.post(
            f'/admin/users/{sales_id}/name',
            data={'_csrf_token': token, 'full_name': 'Trần Thị Mai'},
        )
        assert updated.status_code == 302
        with app.app_context():
            sales = db.session.get(User, sales_id)
            assert sales.full_name == 'Trần Thị Mai'
            listing = client.get('/admin/users').get_data(as_text=True)
            assert 'Trần Thị Mai' in listing
            assert username in listing
    finally:
        with app.app_context():
            sales = User.query.filter_by(username=username).first()
            if sales:
                from app import AuditLog

                AuditLog.query.filter_by(
                    resource_type='User',
                    resource_id=str(sales.id),
                ).delete(synchronize_session=False)
                db.session.delete(sales)
                db.session.commit()


def test_admin_can_edit_sales_account_and_reset_password():
    from app import (
        AuditLog, LoginThrottle, default_organization_id, login_throttle_key,
    )

    suffix = uuid.uuid4().hex
    username = f'edit_sales_{suffix}'
    duplicate_username = f'other_sales_{suffix}'
    password = 'OriginalSalesPassword123!'
    with app.app_context():
        organization_id = default_organization_id()
        sales = User(
            username=username,
            full_name='Original Sales',
            password_hash=generate_password_hash(password),
            role='sales',
            organization_id=organization_id,
        )
        duplicate = User(
            username=duplicate_username,
            full_name='Other Sales',
            password_hash=generate_password_hash(password),
            role='sales',
            organization_id=organization_id,
        )
        db.session.add_all([sales, duplicate])
        db.session.commit()
        sales_id = sales.id
        duplicate_id = duplicate.id
        throttle_key = login_throttle_key(username, '127.0.0.1')
        db.session.add(LoginThrottle(
            throttle_key=throttle_key,
            username=username,
            ip_address='127.0.0.1',
            failed_attempts=5,
            locked_until=datetime.utcnow() + timedelta(minutes=10),
        ))
        db.session.commit()

    client = login_admin(app.test_client())
    token = csrf_token(client, '/admin/users')
    try:
        listing = client.get('/admin/users').get_data(as_text=True)
        assert f'href="/admin/users/{sales_id}/edit"' in listing
        page = client.get(f'/admin/users/{sales_id}/edit')
        assert page.status_code == 200
        assert 'Mật khẩu mới (không bắt buộc)' in page.get_data(as_text=True)
        assert password not in page.get_data(as_text=True)

        duplicate_response = client.post(
            f'/admin/users/{sales_id}/edit',
            data={
                '_csrf_token': token,
                'username': duplicate_username,
                'full_name': 'Should Not Save',
                'password': '',
                'password_confirmation': '',
                'is_active': '1',
            },
        )
        assert duplicate_response.status_code == 400

        invalid = client.post(
            f'/admin/users/{sales_id}/edit',
            data={
                '_csrf_token': token,
                'username': f'changed_{suffix}',
                'full_name': 'Changed Sales',
                'password': 'short',
                'password_confirmation': 'short',
                'is_active': '0',
            },
        )
        assert invalid.status_code == 400

        updated_password = 'NewSalesPassword123!'
        updated = client.post(
            f'/admin/users/{sales_id}/edit',
            data={
                '_csrf_token': token,
                'username': f'  CHANGED_{suffix} ',
                'full_name': 'Changed Sales',
                'password': updated_password,
                'password_confirmation': updated_password,
                'is_active': '0',
            },
        )
        assert updated.status_code == 302
        with app.app_context():
            sales = db.session.get(User, sales_id)
            assert sales.username == f'changed_{suffix}'
            assert sales.full_name == 'Changed Sales'
            assert sales.is_active is False
            assert check_password_hash(sales.password_hash, updated_password)
            assert LoginThrottle.query.filter_by(
                throttle_key=throttle_key,
            ).first() is None
            audit = AuditLog.query.filter_by(
                resource_type='User',
                resource_id=str(sales_id),
                action='user.account_update',
            ).one()
            assert updated_password not in audit.details
            unchanged_password_hash = sales.password_hash

        no_password_change = client.post(
            f'/admin/users/{sales_id}/edit',
            data={
                '_csrf_token': token,
                'username': f'changed_{suffix}',
                'full_name': 'Changed Sales',
                'password': '',
                'password_confirmation': '',
                'is_active': '0',
            },
        )
        assert no_password_change.status_code == 200
        with app.app_context():
            sales = db.session.get(User, sales_id)
            assert sales.password_hash == unchanged_password_hash

        enabled = client.post(
            f'/admin/users/{sales_id}/edit',
            data={
                '_csrf_token': token,
                'username': f'changed_{suffix}',
                'full_name': 'Changed Sales',
                'password': '',
                'password_confirmation': '',
                'is_active': '1',
            },
        )
        assert enabled.status_code == 302
        sales_client = app.test_client()
        signed_in = sales_client.post(
            '/login',
            data={
                'username': f'changed_{suffix}',
                'password': updated_password,
            },
        )
        assert signed_in.status_code == 302
    finally:
        with app.app_context():
            AuditLog.query.filter_by(
                resource_type='User',
                resource_id=str(sales_id),
            ).delete(synchronize_session=False)
            db.session.delete(db.session.get(User, sales_id))
            db.session.delete(db.session.get(User, duplicate_id))
            LoginThrottle.query.filter_by(throttle_key=throttle_key).delete()
            db.session.commit()


def test_sales_cannot_edit_sales_accounts():
    from app import default_organization_id

    suffix = uuid.uuid4().hex
    with app.app_context():
        sales = User(
            username=f'edit_sales_owner_{suffix}',
            password_hash=generate_password_hash('SalesPassword123!'),
            role='sales',
            organization_id=default_organization_id(),
        )
        other_sales = User(
            username=f'edit_sales_target_{suffix}',
            password_hash=generate_password_hash('SalesPassword123!'),
            role='sales',
            organization_id=default_organization_id(),
        )
        db.session.add_all([sales, other_sales])
        db.session.commit()
        sales_id, other_sales_id = sales.id, other_sales.id

    try:
        client = app.test_client()
        assert client.post(
            '/login',
            data={
                'username': f'edit_sales_owner_{suffix}',
                'password': 'SalesPassword123!',
            },
        ).status_code == 302
        assert client.get(f'/admin/users/{other_sales_id}/edit').status_code == 403
    finally:
        with app.app_context():
            db.session.delete(db.session.get(User, sales_id))
            db.session.delete(db.session.get(User, other_sales_id))
            db.session.commit()


def test_user_migration_adds_full_name_to_legacy_table():
    from app import ensure_user_columns

    engine = create_engine('sqlite:///:memory:')
    with engine.begin() as connection:
        connection.execute(text(
            'CREATE TABLE "user" (id INTEGER PRIMARY KEY, username VARCHAR(120))'
        ))

    ensure_user_columns(engine)

    assert 'full_name' in {
        column['name'] for column in inspect(engine).get_columns('user')
    }


def test_admin_can_configure_hanoi_daily_sales_rotation():
    from app import (
        AuditLog,
        HANOI_SALES_ROTATION_SETTING_KEY,
        Setting,
        default_organization_id,
        hanoi_local_date,
    )

    suffix = uuid.uuid4().hex
    with app.app_context():
        organization_id = default_organization_id()
        sales_users = [
            User(
                username=f'hanoi_rotation_{suffix}_{index}',
                full_name=f'Hanoi Sales {index}',
                password_hash=generate_password_hash('SalesPass123!'),
                role='sales',
                organization_id=organization_id,
            )
            for index in (1, 2)
        ]
        db.session.add_all(sales_users)
        db.session.commit()
        sales_ids = [user.id for user in sales_users]

    client = login_admin(app.test_client())
    token = csrf_token(client, '/admin/users')
    try:
        response = client.post(
            '/admin/sales/hanoi-rotation',
            data={
                '_csrf_token': token,
                'hanoi_sales_user_ids': [str(user_id) for user_id in sales_ids],
                'rotation_action': 'save',
            },
        )
        assert response.status_code == 302
        with app.app_context():
            setting = Setting.query.filter_by(
                organization_id=organization_id,
                key=HANOI_SALES_ROTATION_SETTING_KEY,
            ).one()
            config = json.loads(setting.value)
            assert config['user_ids'] == sales_ids
            assert config['start_date'] == hanoi_local_date().isoformat()

        page = client.get('/admin/users')
        assert page.status_code == 200
        html = page.get_data(as_text=True)
        assert 'Mỗi ngày, khách Facebook mới' in html
        assert all(
            f'value="{user_id}" checked' in html for user_id in sales_ids
        )

        disabled = client.post(
            '/admin/sales/hanoi-rotation',
            data={'_csrf_token': token, 'rotation_action': 'disable'},
        )
        assert disabled.status_code == 302
        with app.app_context():
            setting = Setting.query.filter_by(
                organization_id=organization_id,
                key=HANOI_SALES_ROTATION_SETTING_KEY,
            ).one()
            config = json.loads(setting.value)
            assert config['user_ids'] == []
    finally:
        with app.app_context():
            AuditLog.query.filter(
                AuditLog.organization_id == organization_id,
                AuditLog.action.like('sales.hanoi_rotation.%'),
            ).delete(synchronize_session=False)
            Setting.query.filter_by(
                organization_id=organization_id,
                key=HANOI_SALES_ROTATION_SETTING_KEY,
            ).delete(synchronize_session=False)
            User.query.filter(
                User.id.in_(sales_ids),
            ).delete(synchronize_session=False)
            db.session.commit()


def test_protected_routes_require_login():
    response = app.test_client().get('/customers')

    assert response.status_code == 302
    assert '/login' in response.headers['Location']


def test_sales_can_only_access_currently_assigned_customer():
    username = f'sales_{uuid.uuid4().hex}'
    with app.app_context():
        sales = User(
            username=username,
            password_hash=generate_password_hash('SalesPass123!'),
            role='sales',
        )
        db.session.add(sales)
        db.session.flush()
        assigned = Customer(name=f'Assigned {uuid.uuid4().hex}', assigned_user_id=sales.id)
        hidden = Customer(name=f'Hidden {uuid.uuid4().hex}')
        db.session.add_all([assigned, hidden])
        db.session.commit()
        sales_id, assigned_id, hidden_id = sales.id, assigned.id, hidden.id

    try:
        client = app.test_client()
        assert client.post('/login', data={'username': username, 'password': 'SalesPass123!'}).status_code == 302
        assert client.get(f'/customers/{assigned_id}').status_code == 200
        assert client.get(f'/customers/{hidden_id}').status_code == 404
    finally:
        with app.app_context():
            db.session.delete(db.session.get(Customer, assigned_id))
            db.session.delete(db.session.get(Customer, hidden_id))
            db.session.delete(db.session.get(User, sales_id))
            db.session.commit()


def test_sales_cannot_access_admin_area_or_assign_customer():
    username = f'sales_{uuid.uuid4().hex}'
    with app.app_context():
        sales = User(
            username=username,
            password_hash=generate_password_hash('SalesPass123!'),
            role='sales',
        )
        db.session.add(sales)
        db.session.flush()
        customer = Customer(name=f'Assignment {uuid.uuid4().hex}')
        db.session.add(customer)
        db.session.commit()
        sales_id, customer_id = sales.id, customer.id

    try:
        client = app.test_client()
        assert client.post('/login', data={'username': username, 'password': 'SalesPass123!'}).status_code == 302
        assert client.get('/settings').status_code == 403
        assert client.get('/admin/users').status_code == 403
        assert client.post(
            f'/customers/{customer_id}/assign',
            data={'assigned_user_id': sales_id, '_csrf_token': csrf_token(client, '/customers')},
        ).status_code == 403
        assert client.post(
            '/customers/assign-bulk',
            data={
                'customer_ids': [str(customer_id)],
                '_csrf_token': csrf_token(client, '/customers'),
            },
        ).status_code == 403
    finally:
        with app.app_context():
            db.session.delete(db.session.get(Customer, customer_id))
            db.session.delete(db.session.get(User, sales_id))
            db.session.commit()
