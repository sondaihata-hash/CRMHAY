import uuid
import json

from sqlalchemy import create_engine, inspect, text

from app import Customer, User, app, db
from auth_helpers import csrf_token, login_admin
from werkzeug.security import generate_password_hash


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
