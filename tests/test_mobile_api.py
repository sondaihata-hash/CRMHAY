import uuid

from app import (
    ApiToken,
    AuditLog,
    Customer,
    LoginThrottle,
    Notification,
    Order,
    OrderItem,
    Organization,
    User,
    app,
    db,
    default_organization_id,
    login_throttle_key,
)
from auth_helpers import login_admin
from werkzeug.security import generate_password_hash


def test_api_data_is_scoped_to_token_organization_not_browser_session():
    suffix = uuid.uuid4().hex
    with app.app_context():
        organization = Organization(name='Mobile API org', slug=f'mobile-api-{suffix}')
        other_organization = Organization(name='Other API org', slug=f'other-api-{suffix}')
        db.session.add_all([organization, other_organization])
        db.session.flush()
        api_admin = User(
            username=f'api_admin_{suffix}',
            password_hash=generate_password_hash('ApiAdminPass123!'),
            role='admin',
            organization_id=organization.id,
        )
        db.session.add(api_admin)
        db.session.flush()
        visible_customer = Customer(
            name='Visible mobile customer',
            organization_id=organization.id,
        )
        hidden_customer = Customer(
            name='Hidden mobile customer',
            organization_id=other_organization.id,
        )
        db.session.add_all([visible_customer, hidden_customer])
        db.session.flush()
        visible_order = Order(
            organization_id=organization.id,
            customer_id=visible_customer.id,
            sales_user_id=api_admin.id,
            code=f'MOBILE-{suffix}',
            total_amount=100000,
        )
        hidden_order = Order(
            organization_id=other_organization.id,
            customer_id=hidden_customer.id,
            code=f'OTHER-{suffix}',
            total_amount=200000,
        )
        token = f'mobile-token-{suffix}'
        db.session.add_all([
            visible_order,
            hidden_order,
            ApiToken(token=token, user_id=api_admin.id),
        ])
        db.session.commit()
        visible_customer_id = visible_customer.id
        hidden_customer_id = hidden_customer.id
        organization_id = organization.id
        other_organization_id = other_organization.id

    client = app.test_client()
    login_admin(client)
    headers = {'Authorization': f'Bearer {token}'}
    try:
        customers = client.get('/api/customers', headers=headers)
        assert [item['id'] for item in customers.json['customers']] == [visible_customer_id]

        orders = client.get('/api/orders', headers=headers)
        assert [item['code'] for item in orders.json['orders']] == [f'MOBILE-{suffix}']

        detail = client.get(f'/api/customers/{visible_customer_id}', headers=headers)
        assert [item['code'] for item in detail.json['orders']] == [f'MOBILE-{suffix}']
        assert client.get(
            f'/api/customers/{hidden_customer_id}', headers=headers,
        ).status_code == 404

        profile = client.get('/api/profile', headers=headers)
        assert profile.json['user']['username'] == f'api_admin_{suffix}'

        dashboard = client.get('/api/dashboard', headers=headers)
        assert dashboard.json['customer_count'] == 1
        assert dashboard.json['order_count'] == 1
    finally:
        with app.app_context():
            Order.query.filter(
                Order.code.in_([f'MOBILE-{suffix}', f'OTHER-{suffix}']),
            ).delete(synchronize_session=False)
            ApiToken.query.filter_by(token=token).delete(synchronize_session=False)
            Customer.query.filter(
                Customer.id.in_([visible_customer_id, hidden_customer_id]),
            ).delete(synchronize_session=False)
            User.query.filter_by(username=f'api_admin_{suffix}').delete()
            Organization.query.filter(
                Organization.id.in_([organization_id, other_organization_id]),
            ).delete(synchronize_session=False)
            db.session.commit()


def test_api_login_clears_failed_attempts_after_success():
    username = f'api_login_{uuid.uuid4().hex}'
    ip_address = '127.0.0.1'
    throttle_key = login_throttle_key(username, ip_address)
    with app.app_context():
        user = User(
            username=username,
            password_hash=generate_password_hash('ApiLoginPass123!'),
            role='sales',
        )
        db.session.add(user)
        db.session.commit()
        user_id = user.id

    client = app.test_client()
    try:
        failed = client.post(
            '/api/login',
            json={'username': username, 'password': 'incorrect'},
        )
        assert failed.status_code == 401

        successful = client.post(
            '/api/login',
            json={'username': username, 'password': 'ApiLoginPass123!'},
        )
        assert successful.status_code == 200
        assert successful.json['token']

        profile = client.get(
            '/api/profile',
            headers={'Authorization': f"Bearer {successful.json['token']}"},
        )
        assert profile.status_code == 200
        assert profile.json['user']['username'] == username

        with app.app_context():
            assert LoginThrottle.query.filter_by(throttle_key=throttle_key).first() is None
    finally:
        with app.app_context():
            ApiToken.query.filter_by(user_id=user_id).delete(
                synchronize_session=False,
            )
            LoginThrottle.query.filter_by(throttle_key=throttle_key).delete()
            User.query.filter_by(username=username).delete()
            db.session.commit()


def test_api_can_match_or_create_customer_when_creating_order_directly():
    suffix = uuid.uuid4().hex
    with app.app_context():
        organization_id = default_organization_id()
        sales = User(
            username=f'mobile_sales_{suffix}',
            password_hash=generate_password_hash('MobileSalesPass123!'),
            role='sales',
            organization_id=organization_id,
        )
        db.session.add(sales)
        db.session.flush()
        existing_customer = Customer(
            name='Existing mobile customer',
            phone='098 111 2233',
            organization_id=organization_id,
            assigned_user_id=sales.id,
        )
        db.session.add(existing_customer)
        db.session.flush()
        existing_customer_id = existing_customer.id
        sales_id = sales.id
        token = f'mobile-order-token-{suffix}'
        db.session.add(ApiToken(token=token, user_id=sales.id))
        db.session.commit()

    client = app.test_client()
    headers = {'Authorization': f'Bearer {token}'}
    order_ids = []
    new_customer_id = None
    try:
        matched = client.post(
            '/api/orders',
            headers=headers,
            json={
                'customer_name': 'Updated mobile customer',
                'phone': '0981112233',
                'customer_email': 'mobile@example.com',
                'customer_location': 'Đà Nẵng',
                'items': [{
                    'product_name': 'Mobile test product',
                    'unit': 'Thùng',
                    'quantity': 2,
                    'unit_price': 150000,
                }],
            },
        )
        assert matched.status_code == 201
        matched_order = matched.json['order']
        assert matched_order['customer_id'] == existing_customer_id
        assert matched_order['total_amount'] == 300000
        order_ids.append(matched_order['id'])

        created = client.post(
            '/api/orders',
            headers=headers,
            json={
                'customer_name': 'New mobile customer',
                'phone': '0902223344',
                'customer_location': 'Cần Thơ',
                'items': [{
                    'product_name': 'Another mobile test product',
                    'unit': 'Lon',
                    'quantity': 1,
                    'unit_price': 90000,
                }],
            },
        )
        assert created.status_code == 201
        created_order = created.json['order']
        assert created_order['customer_id'] != existing_customer_id
        assert created_order['customer_name'] == 'New mobile customer'
        order_ids.append(created_order['id'])
        new_customer_id = created_order['customer_id']

        with app.app_context():
            customer = db.session.get(Customer, existing_customer_id)
            assert customer.name == 'Updated mobile customer'
            assert customer.email == 'mobile@example.com'
            assert customer.location == 'Đà Nẵng'
            new_customer = db.session.get(Customer, created_order['customer_id'])
            assert new_customer.assigned_user_id == sales_id
            audit = AuditLog.query.filter_by(
                action='order.create',
                resource_id=str(matched_order['id']),
            ).one()
            assert audit.actor_user_id == sales_id
    finally:
        with app.app_context():
            AuditLog.query.filter_by(action='order.create').filter(
                AuditLog.resource_id.in_([str(order_id) for order_id in order_ids]),
            ).delete(synchronize_session=False)
            OrderItem.query.filter(OrderItem.order_id.in_(order_ids)).delete(
                synchronize_session=False,
            )
            Order.query.filter(Order.id.in_(order_ids)).delete(synchronize_session=False)
            ApiToken.query.filter_by(token=token).delete(synchronize_session=False)
            Notification.query.filter(
                Notification.customer_id.in_(
                    [existing_customer_id]
                    + ([new_customer_id] if new_customer_id else []),
                ),
            ).delete(synchronize_session=False)
            Customer.query.filter(
                Customer.id.in_(
                    [existing_customer_id]
                    + ([new_customer_id] if new_customer_id else []),
                ),
            ).delete(synchronize_session=False)
            User.query.filter_by(id=sales_id).delete(synchronize_session=False)
            db.session.commit()


def test_api_login_locks_after_configured_failed_attempts(monkeypatch):
    username = f'api_locked_{uuid.uuid4().hex}'
    ip_address = '127.0.0.1'
    throttle_key = login_throttle_key(username, ip_address)
    monkeypatch.setenv('CRM_LOGIN_MAX_ATTEMPTS', '3')
    client = app.test_client()
    try:
        responses = [
            client.post(
                '/api/login',
                json={'username': username, 'password': 'incorrect'},
            )
            for _ in range(3)
        ]
        assert [response.status_code for response in responses] == [401, 401, 429]
        assert client.post(
            '/api/login',
            json={'username': username, 'password': 'incorrect'},
        ).status_code == 429
    finally:
        with app.app_context():
            LoginThrottle.query.filter_by(throttle_key=throttle_key).delete()
            db.session.commit()
