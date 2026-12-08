import uuid

import app as crm
from app import (
    ApiToken,
    AuditLog,
    Customer,
    CustomerActivity,
    FacebookInboxConversation,
    FacebookInboxMessage,
    FacebookInboxPage,
    LoginThrottle,
    MessageLog,
    Notification,
    Order,
    OrderItem,
    OrderPayment,
    Organization,
    SyncJob,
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


def test_mobile_admin_assignment_and_order_actions_are_tenant_scoped():
    suffix = uuid.uuid4().hex
    with app.app_context():
        organization = Organization(name='Mobile actions org', slug=f'mobile-actions-{suffix}')
        other_organization = Organization(name='Other actions org', slug=f'other-actions-{suffix}')
        db.session.add_all([organization, other_organization])
        db.session.flush()
        admin = User(
            username=f'mobile_admin_{suffix}',
            password_hash=generate_password_hash('MobileAdminPass123!'),
            role='admin',
            organization_id=organization.id,
        )
        sales = User(
            username=f'mobile_actions_sales_{suffix}',
            password_hash=generate_password_hash('MobileSalesPass123!'),
            role='sales',
            organization_id=organization.id,
        )
        other_sales = User(
            username=f'mobile_other_sales_{suffix}',
            password_hash=generate_password_hash('MobileSalesPass123!'),
            role='sales',
            organization_id=other_organization.id,
        )
        db.session.add_all([admin, sales, other_sales])
        db.session.flush()
        customer = Customer(
            name='Mobile actions customer',
            phone='0901112233',
            organization_id=organization.id,
        )
        other_customer = Customer(
            name='Foreign mobile customer',
            organization_id=other_organization.id,
        )
        db.session.add_all([customer, other_customer])
        db.session.flush()
        editable_order = Order(
            organization_id=organization.id,
            customer_id=customer.id,
            sales_user_id=sales.id,
            code=f'MOBILE-EDIT-{suffix}',
            total_amount=100000,
        )
        deletable_order = Order(
            organization_id=organization.id,
            customer_id=customer.id,
            sales_user_id=sales.id,
            code=f'MOBILE-DELETE-{suffix}',
            total_amount=100000,
        )
        production_order = Order(
            organization_id=organization.id,
            customer_id=customer.id,
            sales_user_id=sales.id,
            code=f'MOBILE-PROD-{suffix}',
            total_amount=100000,
        )
        paid_order = Order(
            organization_id=organization.id,
            customer_id=customer.id,
            sales_user_id=sales.id,
            code=f'MOBILE-PAID-{suffix}',
            total_amount=100000,
        )
        foreign_order = Order(
            organization_id=other_organization.id,
            customer_id=other_customer.id,
            code=f'OTHER-MOBILE-{suffix}',
            total_amount=100000,
        )
        db.session.add_all([
            editable_order, deletable_order, production_order, paid_order,
            foreign_order,
        ])
        db.session.flush()
        db.session.add_all([
            OrderItem(
                order_id=production_order.id,
                product_name='Sơn đá',
                unit='thùng',
                quantity=2,
                unit_price=50000,
            ),
            OrderPayment(
                order_id=paid_order.id,
                organization_id=organization.id,
                user_id=admin.id,
                order_code=int(suffix[:12], 16),
                amount=100000,
            ),
            ApiToken(token=f'mobile-actions-admin-{suffix}', user_id=admin.id),
            ApiToken(token=f'mobile-actions-sales-{suffix}', user_id=sales.id),
        ])
        db.session.commit()
        organization_id = organization.id
        other_organization_id = other_organization.id
        admin_id = admin.id
        sales_id = sales.id
        customer_id = customer.id
        customer_ids = [customer.id, other_customer.id]
        order_ids = [
            editable_order.id,
            deletable_order.id,
            production_order.id,
            paid_order.id,
            foreign_order.id,
        ]
        tokens = [f'mobile-actions-admin-{suffix}', f'mobile-actions-sales-{suffix}']

    client = app.test_client()
    admin_headers = {'Authorization': f'Bearer {tokens[0]}'}
    sales_headers = {'Authorization': f'Bearer {tokens[1]}'}
    try:
        users = client.get('/api/admin/users', headers=admin_headers)
        assert users.status_code == 200
        assert [user['id'] for user in users.json['users']] == [sales_id]

        assignment = client.patch(
            f'/api/admin/customers/{customer_id}/assign',
            headers=admin_headers,
            json={'assigned_user_id': str(sales_id)},
        )
        assert assignment.status_code == 200
        assert assignment.json['customer']['assigned_user_id'] == sales_id
        assert client.get(
            '/api/admin/users', headers=sales_headers,
        ).status_code == 403
        assert client.patch(
            f'/api/admin/customers/{customer_id}/assign',
            headers=sales_headers,
            json={'assigned_user_id': None},
        ).status_code == 403
        assert client.patch(
            f'/api/admin/customers/{customer_id}/assign',
            headers=admin_headers,
            json={'assigned_user_id': 99999999},
        ).status_code == 400

        updated = client.put(
            f'/api/orders/{order_ids[0]}',
            headers=sales_headers,
            json={'note': 'Ghi chú từ mobile'},
        )
        assert updated.status_code == 200
        assert updated.json['order']['note'] == 'Ghi chú từ mobile'
        assert client.put(
            f'/api/orders/{order_ids[0]}',
            headers=sales_headers,
            json={'note': 'Không được lưu', 'status': 'Không hợp lệ'},
        ).status_code == 400
        assert client.delete(
            f'/api/orders/{order_ids[4]}', headers=admin_headers,
        ).status_code == 404
        assert client.delete(
            f'/api/orders/{order_ids[3]}', headers=admin_headers,
        ).status_code == 409
        assert client.delete(
            f'/api/orders/{order_ids[1]}', headers=sales_headers,
        ).json == {'ok': True}

        production = client.post(
            f'/api/orders/{order_ids[2]}/production',
            headers=sales_headers,
        )
        assert production.status_code == 200
        assert production.json['order']['status'] == 'Đã gửi sản xuất'
        assert 'Sơn đá' in production.json['message']
        assert 'Mobile actions customer' not in production.json['message']
        assert '0901112233' not in production.json['message']
        assert production.json['zalo_url'] == 'https://zalo.me'

        preflight = client.options(
            f'/api/orders/{order_ids[0]}',
            headers={
                'Origin': 'capacitor://localhost',
                'Access-Control-Request-Method': 'PATCH',
            },
        )
        assert preflight.headers['Access-Control-Allow-Origin'] == 'capacitor://localhost'
        assert {'PATCH', 'DELETE'}.issubset(
            set(preflight.headers['Access-Control-Allow-Methods'].split(', ')),
        )
    finally:
        with app.app_context():
            AuditLog.query.filter(
                AuditLog.actor_user_id.in_([admin_id, sales_id]),
            ).delete(synchronize_session=False)
            OrderPayment.query.filter(OrderPayment.order_id.in_(order_ids)).delete(
                synchronize_session=False,
            )
            OrderItem.query.filter(OrderItem.order_id.in_(order_ids)).delete(
                synchronize_session=False,
            )
            Order.query.filter(Order.id.in_(order_ids)).delete(
                synchronize_session=False,
            )
            ApiToken.query.filter(ApiToken.token.in_(tokens)).delete(
                synchronize_session=False,
            )
            Customer.query.filter(Customer.id.in_(customer_ids)).delete(
                synchronize_session=False,
            )
            User.query.filter(User.id.in_([admin_id, sales_id])).delete(
                synchronize_session=False,
            )
            User.query.filter_by(
                username=f'mobile_other_sales_{suffix}',
            ).delete(synchronize_session=False)
            Organization.query.filter(
                Organization.id.in_([organization_id, other_organization_id]),
            ).delete(synchronize_session=False)
            db.session.commit()


def test_mobile_activity_and_message_endpoints_are_scoped(monkeypatch):
    suffix = uuid.uuid4().hex
    with app.app_context():
        organization = Organization(name='Mobile activity org', slug=f'mobile-activity-{suffix}')
        other_organization = Organization(name='Other activity org', slug=f'other-activity-{suffix}')
        db.session.add_all([organization, other_organization])
        db.session.flush()
        sales = User(
            username=f'mobile_activity_sales_{suffix}',
            password_hash=generate_password_hash('MobileSalesPass123!'),
            role='sales',
            organization_id=organization.id,
        )
        db.session.add(sales)
        db.session.flush()
        customer = Customer(
            name='Mobile activity customer',
            organization_id=organization.id,
            assigned_user_id=sales.id,
        )
        other_customer = Customer(
            name='Foreign activity customer',
            organization_id=other_organization.id,
        )
        db.session.add_all([customer, other_customer])
        db.session.flush()
        token = f'mobile-activity-token-{suffix}'
        db.session.add(ApiToken(token=token, user_id=sales.id))
        db.session.commit()
        organization_id = organization.id
        other_organization_id = other_organization.id
        sales_id = sales.id
        customer_id = customer.id
        customer_ids = [customer.id, other_customer.id]

    monkeypatch.setattr(crm, 'send_zalo_message', lambda customer, message: 'zalo-test-123')
    client = app.test_client()
    headers = {'Authorization': f'Bearer {token}'}
    activity_id = None
    try:
        created = client.post(
            f'/api/customers/{customer_id}/activities',
            headers=headers,
            json={
                'type': 'call',
                'channel': 'phone',
                'note': 'Đang gọi khách',
            },
        )
        assert created.status_code == 201
        activity_id = created.json['activity']['id']
        assert created.json['activity']['status'] == 'initiated'

        updated = client.patch(
            f'/api/customers/{customer_id}/activities/{activity_id}',
            headers=headers,
            json={
                'status': 'completed',
                'started_at': '2026-12-01T10:00:00+07:00',
                'ended_at': '2026-12-01T10:01:00+07:00',
                'duration_seconds': 60,
            },
        )
        assert updated.status_code == 200
        assert updated.json['activity']['status'] == 'completed'
        assert updated.json['activity']['duration_seconds'] == 60
        assert updated.json['activity']['started_at'].startswith('2026-12-01T03:00:00')

        sent = client.post(
            f'/api/customers/{customer_id}/messages',
            headers=headers,
            json={'channel': 'zalo', 'message': 'Xin chào'},
        )
        assert sent.status_code == 201
        assert sent.json['message']['message'] == 'Xin chào'
        assert sent.json['mocked'] is False
        monkeypatch.setattr(
            crm,
            'send_zalo_message',
            lambda customer, message: 'failed-zalo-test',
        )
        failed_send = client.post(
            f'/api/customers/{customer_id}/messages',
            headers=headers,
            json={'channel': 'zalo', 'message': 'Tin không được lưu'},
        )
        assert failed_send.status_code == 502
        monkeypatch.setattr(
            crm,
            'send_zalo_message',
            lambda customer, message: 'mock-zalo-test',
        )
        unconfigured_send = client.post(
            f'/api/customers/{customer_id}/messages',
            headers=headers,
            json={'channel': 'zalo', 'message': 'Tin chưa gửi'},
        )
        assert unconfigured_send.status_code == 503
        detail = client.get(
            f'/api/customers/{customer_id}', headers=headers,
        )
        assert detail.status_code == 200
        assert detail.json['activities'][0]['id'] == activity_id
        assert detail.json['messages'][0]['message'] == 'Xin chào'
        assert len(detail.json['messages']) == 1
        assert client.post(
            f'/api/customers/{customer_ids[1]}/activities',
            headers=headers,
            json={'type': 'call', 'channel': 'phone'},
        ).status_code == 404
        assert client.post(
            f'/api/customers/{customer_ids[1]}/messages',
            headers=headers,
            json={'channel': 'zalo', 'message': 'Không được gửi'},
        ).status_code == 404
    finally:
        with app.app_context():
            CustomerActivity.query.filter_by(
                organization_id=organization_id,
            ).delete(synchronize_session=False)
            MessageLog.query.filter_by(customer_id=customer_id).delete(
                synchronize_session=False,
            )
            AuditLog.query.filter(
                AuditLog.actor_user_id == sales_id,
            ).delete(synchronize_session=False)
            ApiToken.query.filter_by(token=token).delete(synchronize_session=False)
            Customer.query.filter(Customer.id.in_(customer_ids)).delete(
                synchronize_session=False,
            )
            User.query.filter_by(id=sales_id).delete(synchronize_session=False)
            Organization.query.filter(
                Organization.id.in_([organization_id, other_organization_id]),
            ).delete(synchronize_session=False)
            db.session.commit()


def test_mobile_facebook_message_uses_customer_conversation(monkeypatch):
    suffix = uuid.uuid4().hex
    page_id = f'page-{suffix}'
    with app.app_context():
        organization = Organization(name='Mobile Facebook org', slug=f'mobile-facebook-{suffix}')
        db.session.add(organization)
        db.session.flush()
        sales = User(
            username=f'mobile_facebook_sales_{suffix}',
            password_hash=generate_password_hash('MobileSalesPass123!'),
            role='sales',
            organization_id=organization.id,
        )
        db.session.add(sales)
        db.session.flush()
        customer = Customer(
            name='Mobile Facebook customer',
            facebook_id=f'fb-{suffix}',
            organization_id=organization.id,
            assigned_user_id=sales.id,
        )
        db.session.add(customer)
        db.session.flush()
        page = FacebookInboxPage(
            organization_id=organization.id,
            page_id=page_id,
            page_name='Mobile test Page',
        )
        conversation = FacebookInboxConversation(
            organization_id=organization.id,
            page_id=page_id,
            page_name='Mobile test Page',
            conversation_id=f'conversation-{suffix}',
            customer_id=customer.id,
            participant_id=customer.facebook_id,
            participant_name=customer.name,
        )
        db.session.add_all([page, conversation])
        db.session.flush()
        db.session.add(FacebookInboxMessage(
            organization_id=organization.id,
            page_id=page_id,
            inbox_conversation_id=conversation.id,
            external_message_id=f'incoming-{suffix}',
            sender_id=customer.facebook_id,
            sender_name=customer.name,
            direction='incoming',
            message_text='Tin khách gửi',
            attachments='[]',
        ))
        token = f'mobile-facebook-token-{suffix}'
        db.session.add(ApiToken(token=token, user_id=sales.id))
        db.session.commit()
        organization_id = organization.id
        sales_id = sales.id
        customer_id = customer.id
        conversation_id = conversation.id

    calls = []

    def fake_post(endpoint, access_token, payload):
        calls.append((endpoint, access_token, payload))
        return {'message_id': f'facebook-message-{suffix}'}

    monkeypatch.setattr(
        crm,
        'get_facebook_inbox_pages',
        lambda: [{'id': page_id, 'access_token': 'test-page-token'}],
    )
    monkeypatch.setattr(crm, 'post_facebook_json', fake_post)
    client = app.test_client()
    try:
        response = client.post(
            f'/api/customers/{customer_id}/messages',
            headers={'Authorization': f'Bearer {token}'},
            json={'channel': 'facebook', 'message': 'Xin chào từ mobile'},
        )
        assert response.status_code == 200
        assert calls[0][0] == f'{page_id}/messages'
        assert calls[0][1] == 'test-page-token'
        assert calls[0][2]['message']['text'] == 'Xin chào từ mobile'
        assert response.json['message_id'] == f'facebook-message-{suffix}'
        detail = client.get(
            f'/api/customers/{customer_id}',
            headers={'Authorization': f'Bearer {token}'},
        )
        facebook_history = [
            message for message in detail.json['messages']
            if message['channel'] == 'facebook'
        ]
        assert [message['sender_type'] for message in facebook_history] == [
            'customer',
            'sales',
        ]
        assert [message['message'] for message in facebook_history] == [
            'Tin khách gửi',
            'Xin chào từ mobile',
        ]
        with app.app_context():
            saved_message = FacebookInboxMessage.query.filter_by(
                inbox_conversation_id=conversation_id,
                external_message_id=f'facebook-message-{suffix}',
            ).one()
            assert saved_message.message_text == 'Xin chào từ mobile'
            assert MessageLog.query.filter_by(
                customer_id=customer_id,
                channel='facebook',
            ).count() == 1
    finally:
        with app.app_context():
            FacebookInboxMessage.query.filter_by(
                organization_id=organization_id,
            ).delete(synchronize_session=False)
            MessageLog.query.filter_by(customer_id=customer_id).delete(
                synchronize_session=False,
            )
            AuditLog.query.filter(
                AuditLog.actor_user_id == sales_id,
            ).delete(synchronize_session=False)
            FacebookInboxConversation.query.filter_by(
                organization_id=organization_id,
            ).delete(synchronize_session=False)
            FacebookInboxPage.query.filter_by(
                organization_id=organization_id,
            ).delete(synchronize_session=False)
            ApiToken.query.filter_by(token=token).delete(synchronize_session=False)
            Customer.query.filter_by(id=customer_id).delete(
                synchronize_session=False,
            )
            User.query.filter_by(id=sales_id).delete(synchronize_session=False)
            Organization.query.filter_by(id=organization_id).delete(
                synchronize_session=False,
            )
            db.session.commit()


def test_mobile_sync_and_version_endpoints(monkeypatch):
    suffix = uuid.uuid4().hex
    with app.app_context():
        organization = Organization(name='Mobile sync org', slug=f'mobile-sync-{suffix}')
        db.session.add(organization)
        db.session.flush()
        admin = User(
            username=f'mobile_sync_admin_{suffix}',
            password_hash=generate_password_hash('MobileAdminPass123!'),
            role='admin',
            organization_id=organization.id,
        )
        db.session.add(admin)
        db.session.flush()
        token = f'mobile-sync-token-{suffix}'
        db.session.add(ApiToken(token=token, user_id=admin.id))
        db.session.commit()
        organization_id = organization.id
        admin_id = admin.id

    class FakeThread:
        def __init__(self, *args, **kwargs):
            self.started = False

        def start(self):
            self.started = True

    monkeypatch.setattr(crm, 'get_facebook_token', lambda: 'test-token')
    monkeypatch.setattr(crm, 'celery', None)
    monkeypatch.setattr(crm.threading, 'Thread', FakeThread)
    client = app.test_client()
    try:
        headers = {'Authorization': f'Bearer {token}'}
        first = client.post('/api/admin/sync-facebook', headers=headers)
        assert first.status_code == 202
        second = client.post('/api/admin/sync-facebook', headers=headers)
        assert second.status_code == 202
        assert second.json['job_id'] == first.json['job_id']

        monkeypatch.setattr(crm, 'get_facebook_token', lambda: '')
        unavailable = client.post('/api/admin/sync-facebook', headers=headers)
        assert unavailable.status_code == 503

        monkeypatch.setenv('CRM_MOBILE_VERSION', '1.6.0')
        monkeypatch.setenv(
            'CRM_MOBILE_DOWNLOAD_URL',
            'https://downloads.crmhay.cloud/crmhay-mobile.apk',
        )
        version = client.get('/api/mobile/version')
        assert version.json == {
            'version': '1.6.0',
            'download_url': 'https://downloads.crmhay.cloud/crmhay-mobile.apk',
        }
        monkeypatch.setenv('CRM_MOBILE_DOWNLOAD_URL', 'http://example.com/app.apk')
        assert client.get('/api/mobile/version').status_code == 500
        monkeypatch.setenv('CRM_MOBILE_DOWNLOAD_URL', 'https://[invalid')
        assert client.get('/api/mobile/version').status_code == 500
    finally:
        with app.app_context():
            SyncJob.query.filter_by(organization_id=organization_id).delete(
                synchronize_session=False,
            )
            ApiToken.query.filter_by(token=token).delete(synchronize_session=False)
            User.query.filter_by(id=admin_id).delete(synchronize_session=False)
            Organization.query.filter_by(id=organization_id).delete(
                synchronize_session=False,
            )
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
