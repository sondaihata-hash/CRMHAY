import app as app_module
import hashlib
import hmac
import json
import uuid
from datetime import datetime

from sqlalchemy import create_engine, inspect, text

from app import (
    Customer,
    AuditLog,
    ApiToken,
    Notification,
    FacebookInboxConversation,
    FacebookInboxMessage,
    FacebookInboxPage,
    HanoiSalesDailyRotation,
    MessageLog,
    Setting,
    SyncJob,
    User,
    app,
    db,
    default_organization_id,
    extract_location,
    normalize_location_name,
    persist_customer_region_if_blank,
    get_facebook_page_sales_assignments,
    hanoi_local_date,
    import_facebook_messages,
    process_facebook_webhook_message,
    sync_facebook_inbox,
    upsert_facebook_inbox_conversation,
    run_scheduled_facebook_inbox_sync,
)
from auth_helpers import csrf_token, login_admin
from werkzeug.security import generate_password_hash


def create_inbox_fixture():
    suffix = uuid.uuid4().hex
    with app.app_context():
        organization_id = default_organization_id()
        sales = User(
            username=f'inbox_sales_{suffix}',
            password_hash=generate_password_hash('SalesPass123!'),
            role='sales',
            organization_id=organization_id,
        )
        db.session.add(sales)
        db.session.flush()
        customer = Customer(
            name=f'Inbox Customer {suffix}',
            facebook_id=f'PSID_{suffix}',
            organization_id=organization_id,
            assigned_user_id=sales.id,
            source='facebook',
        )
        db.session.add(customer)
        db.session.flush()
        page = FacebookInboxPage(
            organization_id=organization_id,
            page_id=f'PAGE_{suffix}',
            page_name='CRM HAY Page',
        )
        conversation = FacebookInboxConversation(
            organization_id=organization_id,
            page_id=page.page_id,
            page_name=page.page_name,
            conversation_id=f'CONV_{suffix}',
            participant_id=customer.facebook_id,
            participant_name=customer.name,
            customer_id=customer.id,
            last_message_text='Xin chào',
        )
        db.session.add_all([page, conversation])
        db.session.commit()
        return {
            'organization_id': organization_id,
            'sales_id': sales.id,
            'sales_username': sales.username,
            'customer_id': customer.id,
            'page_id': page.page_id,
            'conversation_id': conversation.id,
            'page_name': page.page_name,
            'participant_id': customer.facebook_id,
        }


def cleanup_inbox_fixture(fixture):
    with app.app_context():
        db.session.query(AuditLog).filter(db.or_(
            AuditLog.actor_user_id == fixture['sales_id'],
            db.and_(
                AuditLog.resource_type == 'FacebookInboxConversation',
                AuditLog.resource_id == str(fixture['conversation_id']),
            ),
        )).delete(synchronize_session=False)
        conversation = db.session.get(
            FacebookInboxConversation, fixture['conversation_id'],
        )
        if conversation:
            FacebookInboxMessage.query.filter_by(
                inbox_conversation_id=conversation.id,
            ).delete(synchronize_session=False)
            db.session.delete(conversation)
        MessageLog.query.filter_by(customer_id=fixture['customer_id']).delete(
            synchronize_session=False,
        )
        db.session.query(FacebookInboxPage).filter_by(
            organization_id=fixture['organization_id'],
            page_id=fixture['page_id'],
        ).delete(synchronize_session=False)
        customer = db.session.get(Customer, fixture['customer_id'])
        if customer:
            db.session.delete(customer)
        sales = db.session.get(User, fixture['sales_id'])
        if sales:
            db.session.delete(sales)
        db.session.commit()



def test_inbox_links_existing_facebook_customer_without_phone():
    fixture = create_inbox_fixture()
    try:
        with app.app_context():
            customer = db.session.get(Customer, fixture['customer_id'])
            assert not customer.phone
            conversation = upsert_facebook_inbox_conversation(
                fixture['organization_id'],
                {
                    'id': fixture['page_id'],
                    'name': fixture['page_name'],
                },
                {
                    'id': f"CONV_{uuid.uuid4().hex}",
                    'participants': {'data': [
                        {'id': fixture['page_id'], 'name': fixture['page_name']},
                        {'id': fixture['participant_id'], 'name': customer.name},
                    ]},
                    'messages': {'data': []},
                },
            )
            assert conversation is not None
            assert conversation.customer_id == customer.id
    finally:
        cleanup_inbox_fixture(fixture)



def test_facebook_monitor_dashboard_reports_database_counts():
    fixture = create_inbox_fixture()
    try:
        client = login_admin(app.test_client())
        page = client.get('/messages/monitor')
        assert page.status_code == 200
        assert 'Trung tâm giám sát Facebook' in page.get_data(as_text=True)

        with app.app_context():
            db.session.add(SyncJob(
                id=str(uuid.uuid4()),
                organization_id=fixture['organization_id'],
                status='running',
                message='Page 3/7: đã quét 2370 cuộc hội thoại',
            ))
            db.session.add(SyncJob(
                id=str(uuid.uuid4()),
                organization_id=fixture['organization_id'],
                status='running',
                message='Đồng bộ hộp thư Messenger: đang tải...',
            ))
            db.session.commit()

        response = client.get('/api/messages/monitor/status')
        assert response.status_code == 200
        payload = response.get_json()
        assert payload['sync_job']['message'].startswith(
            'Đồng bộ hộp thư Messenger:'
        )
        assert payload['page_count'] >= 1
        assert payload['conversation_count'] >= 1
        assert isinstance(payload['message_count'], int)
        assert 'token_configured' in payload
        assert 'app_secret_configured' in payload
        assert 'verify_token_configured' in payload
    finally:
        cleanup_inbox_fixture(fixture)



def test_scheduled_inbox_sync_creates_visible_messenger_job(monkeypatch):
    with app.app_context():
        organization_id = default_organization_id()
    monkeypatch.setattr(app_module, 'default_organization_id', lambda: organization_id)
    monkeypatch.setattr(app_module, 'get_facebook_token', lambda: 'test-token')

    def fake_sync(job_id, requested_page_id=None):
        with app.app_context():
            job = db.session.get(SyncJob, job_id)
            assert job is not None
            job.status = 'success'
            job.imported = 12
            job.updated = 2
            job.message = 'Đồng bộ hộp thư Messenger: hoàn tất 12 hội thoại từ 2 Page.'
            job.finished_at = datetime.utcnow()
            db.session.commit()

    monkeypatch.setattr(app_module, '_run_facebook_inbox_sync', fake_sync)
    run_scheduled_facebook_inbox_sync()

    with app.app_context():
        job = SyncJob.query.filter(
            SyncJob.organization_id == organization_id,
            SyncJob.message.like('Đồng bộ hộp thư Messenger:%'),
        ).order_by(SyncJob.created_at.desc()).first()
        assert job is not None
        assert job.status == 'success'
        assert job.imported == 12
        assert job.updated == 2
        db.session.delete(job)
        db.session.commit()


def test_messages_route_opens_inbox_and_adds_navigation_link():
    anonymous = app.test_client().get('/messages')
    assert anonymous.status_code == 302

    client = login_admin(app.test_client())
    response = client.get('/messages')
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert 'Facebook Messenger' in html
    assert 'messengerUnreadBadge' in html
    assert 'Tự động cập nhật' in html
    assert 'inbox-sync' not in html
    navigation = html.split(
        '<ul class="navbar-nav me-auto mb-2 mb-lg-0">', 1,
    )[1].split('</ul>', 1)[0]
    assert 'href="/messages"' in navigation
    assert 'Tin nhắn' in navigation
    assert 'Nhắc việc' not in navigation



def test_inbox_can_mark_unread_conversation_as_read_from_list_action():
    fixture = create_inbox_fixture()
    try:
        with app.app_context():
            conversation = db.session.get(
                FacebookInboxConversation, fixture['conversation_id'],
            )
            conversation.is_unread = True
            db.session.commit()

        client = login_admin(app.test_client())
        csrf = csrf_token(client, '/messages')
        inbox = client.get('/messages')
        html = inbox.get_data(as_text=True)
        assert 'Đánh dấu đã đọc' in html

        response = client.patch(
            f"/api/messenger/conversations/{fixture['conversation_id']}",
            json={'is_unread': False},
            headers={'X-CSRF-Token': csrf},
        )
        assert response.status_code == 200
        assert response.json['conversation']['is_unread'] is False
        with app.app_context():
            conversation = db.session.get(
                FacebookInboxConversation, fixture['conversation_id'],
            )
            assert conversation.is_unread is False
    finally:
        cleanup_inbox_fixture(fixture)


def test_sales_messenger_inbox_and_unread_count_are_assignment_scoped():
    fixture = create_inbox_fixture()
    other_fixture = create_inbox_fixture()
    try:
        with app.app_context():
            db.session.get(
                FacebookInboxConversation, fixture['conversation_id'],
            ).is_unread = True
            db.session.get(
                FacebookInboxConversation, other_fixture['conversation_id'],
            ).is_unread = True
            db.session.commit()

        sales_client = app.test_client()
        login = sales_client.post(
            '/login',
            data={
                'username': fixture['sales_username'],
                'password': 'SalesPass123!',
            },
        )
        assert login.status_code == 302

        inbox = sales_client.get('/messages')
        assert inbox.status_code == 200
        assert 'Facebook Messenger' in inbox.get_data(as_text=True)

        unread = sales_client.get('/api/messenger/unread-count')
        assert unread.status_code == 200
        assert unread.json == {'unread_count': 1}

        conversations = sales_client.get('/api/messenger/conversations')
        assert [
            item['id'] for item in conversations.json['conversations']
        ] == [fixture['conversation_id']]

        admin_client = login_admin(app.test_client())
        admin_unread = admin_client.get('/api/messenger/unread-count')
        assert admin_unread.json == {'unread_count': 2}
    finally:
        cleanup_inbox_fixture(other_fixture)
        cleanup_inbox_fixture(fixture)


def test_customer_profile_shows_only_its_messenger_conversations():
    fixture = create_inbox_fixture()
    other_fixture = create_inbox_fixture()
    try:
        with app.app_context():
            db.session.add(FacebookInboxMessage(
                organization_id=fixture['organization_id'],
                page_id=fixture['page_id'],
                inbox_conversation_id=fixture['conversation_id'],
                external_message_id=f'profile-message-{uuid.uuid4().hex}',
                sender_id=fixture['participant_id'],
                sender_name='Facebook Customer',
                direction='incoming',
                message_text='Tôi cần báo giá',
            ))
            db.session.commit()

        client = login_admin(app.test_client())
        response = client.get(
            f"/api/customers/{fixture['customer_id']}/messenger/conversations",
        )
        assert response.status_code == 200
        assert [
            item['id'] for item in response.json['conversations']
        ] == [fixture['conversation_id']]

        profile = client.get(f"/customers/{fixture['customer_id']}")
        assert profile.status_code == 200
        html = profile.get_data(as_text=True)
        assert 'Facebook Messenger' in html
        assert 'Tin nhắn với' in html
        assert 'customerMessengerMessages' in html
        assert '/api/customers/${customerId}/messenger/conversations' in html
        assert 'Khách hàng chưa có hội thoại Messenger được đồng bộ.' in html

        thread = client.get(
            f"/api/messenger/conversations/{fixture['conversation_id']}",
        )
        assert thread.status_code == 200
        assert [item['text'] for item in thread.json['messages']] == [
            'Tôi cần báo giá',
        ]
    finally:
        cleanup_inbox_fixture(other_fixture)
        cleanup_inbox_fixture(fixture)


def test_sales_cannot_access_admin_messenger_configuration():
    fixture = create_inbox_fixture()
    try:
        client = app.test_client()
        login = client.post(
            '/login',
            data={
                'username': fixture['sales_username'],
                'password': 'SalesPass123!',
            },
        )
        assert login.status_code == 302

        assert client.get('/settings').status_code == 403
        assert client.get('/messages/settings').status_code == 403
    finally:
        cleanup_inbox_fixture(fixture)


def test_facebook_inbox_sync_keeps_phone_less_threads_without_customer_rows(monkeypatch):
    suffix = uuid.uuid4().hex
    page_id = f'SYNC_PAGE_{suffix}'
    message_id = f'SYNC_MESSAGE_{suffix}'
    phone_message_id = f'SYNC_PHONE_MESSAGE_{suffix}'
    phone_facebook_id = f'SYNC_PHONE_PSID_{suffix}'
    organization_id = None
    with app.app_context():
        organization_id = default_organization_id()
    page = {'id': page_id, 'name': 'Shop Page', 'access_token': 'test-token'}
    customer_id = None
    no_phone_conversation_id = f'SYNC_CONV_{suffix}'
    phone_conversation_id = f'SYNC_PHONE_CONV_{suffix}'
    raw_conversation = {
        'id': no_phone_conversation_id,
        'participants': {'data': [
            {'id': page_id, 'name': 'Shop Page'},
            {'id': f'SYNC_PSID_{suffix}', 'name': 'Facebook User'},
        ]},
        'messages': {'data': [{
            'id': message_id,
            'from': {'id': f'SYNC_PSID_{suffix}', 'name': 'Facebook User'},
            'message': 'Tôi cần báo giá',
            'created_time': '2026-01-02T03:04:05+0000',
        }]},
    }
    phone_conversation = {
        'id': phone_conversation_id,
        'participants': {'data': [
            {'id': page_id, 'name': 'Shop Page'},
            {'id': phone_facebook_id, 'name': 'Facebook User With Phone'},
        ]},
        'messages': {'data': [{
            'id': phone_message_id,
            'from': {'id': phone_facebook_id, 'name': 'Facebook User With Phone'},
            'message': 'Liên hệ 0912345678',
            'created_time': '2026-01-03T03:04:05+0000',
        }]},
    }

    monkeypatch.setattr('app.get_facebook_inbox_pages', lambda: [page])
    monkeypatch.setattr(
        'app.fetch_facebook_json',
        lambda endpoint, token, params=None: {
            'data': [raw_conversation, phone_conversation],
        },
    )
    try:
        with app.app_context():
            imported, pages = sync_facebook_inbox(organization_id)
            no_phone_conversation = FacebookInboxConversation.query.filter_by(
                organization_id=organization_id,
                page_id=page_id,
                conversation_id=no_phone_conversation_id,
            ).one()
            phone_conversation = FacebookInboxConversation.query.filter_by(
                organization_id=organization_id,
                page_id=page_id,
                conversation_id=phone_conversation_id,
            ).one()
            message = FacebookInboxMessage.query.filter_by(
                organization_id=organization_id,
                page_id=page_id,
                external_message_id=message_id,
            ).one()
            phone_message = FacebookInboxMessage.query.filter_by(
                organization_id=organization_id,
                page_id=page_id,
                external_message_id=phone_message_id,
            ).one()
            assert imported == 2
            assert pages == [{'id': page_id, 'name': 'Shop Page'}]
            assert no_phone_conversation.customer is None
            assert no_phone_conversation.customer_id is None
            assert no_phone_conversation.participant_name == 'Facebook User'
            assert no_phone_conversation.last_message_text == 'Tôi cần báo giá'
            assert message.direction == 'incoming'
            assert message.message_text == 'Tôi cần báo giá'
            assert phone_conversation.customer.phone == '0912345678'
            assert phone_message.direction == 'incoming'
            customer_id = phone_conversation.customer_id
    finally:
        with app.app_context():
            FacebookInboxMessage.query.filter_by(page_id=page_id).delete(
                synchronize_session=False,
            )
            FacebookInboxConversation.query.filter_by(
                organization_id=organization_id,
                page_id=page_id,
            ).delete(synchronize_session=False)
            db.session.query(FacebookInboxPage).filter_by(page_id=page_id).delete(
                synchronize_session=False,
            )
            customer = db.session.get(Customer, customer_id)
            if customer:
                db.session.delete(customer)
            db.session.commit()


def test_facebook_webhook_assigns_new_hanoi_customer_to_daily_sales():
    suffix = uuid.uuid4().hex
    page_id = f'HANOI_WEBHOOK_PAGE_{suffix}'
    participant_id = f'HANOI_WEBHOOK_PSID_{suffix}'
    message_id = f'HANOI_WEBHOOK_MESSAGE_{suffix}'
    with app.app_context():
        organization_id = default_organization_id()
        sales_users = [
            User(
                username=f'hanoi_webhook_sales_{suffix}_{index}',
                full_name=f'Hanoi Webhook Sales {index}',
                password_hash=generate_password_hash('SalesPass123!'),
                role='sales',
                organization_id=organization_id,
            )
            for index in (1, 2, 3)
        ]
        db.session.add_all(sales_users)
        db.session.flush()
        sales_ids = [user.id for user in sales_users]
        today = hanoi_local_date()
        db.session.add(Setting(
            organization_id=organization_id,
            key='HANOI_SALES_DAILY_ROTATION',
            value=json.dumps({
                'user_ids': sales_ids[:2],
                'start_date': today.isoformat(),
            }),
        ))
        db.session.commit()

    try:
        with app.app_context():
            process_facebook_webhook_message(
                organization_id,
                {'id': page_id, 'name': 'Hanoi Webhook Page'},
                {
                    'sender': {'id': participant_id},
                    'recipient': {'id': page_id},
                    'timestamp': int(datetime.utcnow().timestamp() * 1000),
                    'message': {
                        'mid': message_id,
                        'text': 'Mình ở Hà Nội, số điện thoại 0912345678',
                    },
                },
                page_sales_assignments={page_id: sales_ids[2]},
            )
            db.session.commit()
            customer = Customer.query.filter_by(
                organization_id=organization_id,
                facebook_id=participant_id,
            ).one()
            assert customer.location == 'Hà Nội'
            assert customer.assigned_user_id == sales_ids[0]
            assert customer.auto_assigned_page_id is None
            assert FacebookInboxMessage.query.filter_by(
                organization_id=organization_id,
                page_id=page_id,
                external_message_id=message_id,
            ).count() == 1
    finally:
        with app.app_context():
            FacebookInboxMessage.query.filter_by(
                organization_id=organization_id,
                page_id=page_id,
            ).delete(synchronize_session=False)
            FacebookInboxConversation.query.filter_by(
                organization_id=organization_id,
                page_id=page_id,
            ).delete(synchronize_session=False)
            customer = Customer.query.filter_by(
                organization_id=organization_id,
                facebook_id=participant_id,
            ).first()
            if customer:
                db.session.delete(customer)
            HanoiSalesDailyRotation.query.filter_by(
                organization_id=organization_id,
                rotation_date=today,
            ).delete(synchronize_session=False)
            Setting.query.filter_by(
                organization_id=organization_id,
                key='HANOI_SALES_DAILY_ROTATION',
            ).delete(synchronize_session=False)
            User.query.filter(User.id.in_(sales_ids)).delete(
                synchronize_session=False,
            )
            db.session.commit()


def test_facebook_inbox_sync_links_same_phone_across_pages_without_duplicate_customers(
    monkeypatch,
):
    suffix = uuid.uuid4().hex
    organization_id = None
    phone = '09' + str(uuid.uuid4().int % 100000000).zfill(8)
    phone_in_message = f'+84 {phone[1:]}'
    page_ids = [f'SHOP_PAGE_A_{suffix}', f'SHOP_PAGE_B_{suffix}']
    conversation_ids = [f'SHOP_CONV_A_{suffix}', f'SHOP_CONV_B_{suffix}']
    message_ids = [f'SHOP_MESSAGE_A_{suffix}', f'SHOP_MESSAGE_B_{suffix}']
    participant_ids = [f'SHOP_PSID_A_{suffix}', f'SHOP_PSID_B_{suffix}']
    api_token = f'cross-page-history-{suffix}'
    history_urls = {
        page_id: f'https://graph.facebook.test/{page_id}/older-messages'
        for page_id in page_ids
    }
    customer_id = None
    with app.app_context():
        organization_id = default_organization_id()
        customer = Customer(
            organization_id=organization_id,
            name=f'Existing CRM customer {suffix}',
            facebook_id=f'EXISTING_FB_{suffix}',
            phone=phone,
            source='manual',
        )
        db.session.add(customer)
        db.session.commit()
        customer_id = customer.id
        admin = User.query.filter_by(
            organization_id=organization_id,
            role='admin',
        ).first()
        db.session.add(ApiToken(token=api_token, user_id=admin.id))
        db.session.commit()

    pages = [
        {'id': page_ids[index], 'name': f'Shop {index + 1}', 'access_token': 'test-token'}
        for index in range(2)
    ]
    conversations = {
        page_ids[index]: {
            'id': conversation_ids[index],
            'participants': {'data': [
                {'id': page_ids[index], 'name': f'Shop {index + 1}'},
                {'id': participant_ids[index], 'name': f'Facebook name {index + 1}'},
            ]},
            'messages': {
                'data': [{
                    'id': message_ids[index],
                    'from': {
                        'id': participant_ids[index],
                        'name': f'Facebook name {index + 1}',
                    },
                    'message': f'Tin mới từ page {index + 1}',
                    'created_time': f'2026-03-0{index + 1}T03:04:05+0000',
                }],
                'paging': {'next': history_urls[page_ids[index]]},
            },
        }
        for index in range(2)
    }
    older_messages = {
        history_urls[page_ids[index]]: {
            'data': [{
                'id': f'OLD_{message_ids[index]}',
                'from': {
                    'id': participant_ids[index],
                    'name': f'Facebook name {index + 1}',
                },
                'message': f'Liên hệ {phone_in_message} từ page {index + 1}',
                'created_time': (
                    '2026-02-02T03:04:05+0000'
                    if index == 0
                    else '2026-02-01T03:04:05+0000'
                ),
            }],
        }
        for index in range(2)
    }

    monkeypatch.setattr('app.get_facebook_inbox_pages', lambda: pages)
    history_fetches = []
    monkeypatch.setattr(
        'app.fetch_facebook_json',
        lambda endpoint, token, params=None: (
            history_fetches.append(endpoint) or older_messages[endpoint]
            if endpoint in older_messages
            else {'data': [conversations[endpoint.split('/')[0]]]}
        ),
    )
    try:
        with app.app_context():
            imported, synced_pages = sync_facebook_inbox(organization_id)
            saved_customer = db.session.get(Customer, customer_id)
            saved_conversations = FacebookInboxConversation.query.filter(
                FacebookInboxConversation.organization_id == organization_id,
                FacebookInboxConversation.page_id.in_(page_ids),
            ).order_by(FacebookInboxConversation.page_id).all()
            saved_messages = FacebookInboxMessage.query.filter(
                FacebookInboxMessage.organization_id == organization_id,
                FacebookInboxMessage.page_id.in_(page_ids),
            ).all()

            assert imported == 2
            assert len(synced_pages) == 2
            assert Customer.query.filter_by(
                organization_id=organization_id,
                phone=phone,
            ).count() == 1
            assert saved_customer.name == f'Existing CRM customer {suffix}'
            assert saved_customer.facebook_id == f'EXISTING_FB_{suffix}'
            assert saved_customer.source == 'manual'
            assert saved_customer.phone_source_page_id == page_ids[1]
            assert saved_customer.phone_source_at == datetime(2026, 2, 1, 3, 4, 5)
            assert saved_customer.page_name == 'Shop 2'
            assert len(saved_conversations) == 2
            assert {conversation.customer_id for conversation in saved_conversations} == {
                customer_id,
            }
            assert {conversation.participant_id for conversation in saved_conversations} == set(
                participant_ids,
            )
            assert len(saved_messages) == 4
            assert {message.page_id for message in saved_messages} == set(page_ids)
            assert sum(
                phone_in_message in message.message_text for message in saved_messages
            ) == 2
            assert {conversation.history_synced for conversation in saved_conversations} == {
                True,
            }
            history_response = app.test_client().get(
                f'/api/customers/{customer_id}',
                headers={'Authorization': f'Bearer {api_token}'},
            )
            assert history_response.status_code == 200
            history_messages = history_response.get_json()['messages']
            assert {
                message['message']
                for message in history_messages
                if message['channel'] == 'facebook'
            } == {
                'Tin mới từ page 1',
                'Tin mới từ page 2',
                f'Liên hệ {phone_in_message} từ page 1',
                f'Liên hệ {phone_in_message} từ page 2',
            }

            sync_facebook_inbox(organization_id)
            assert len(history_fetches) == 2
            assert FacebookInboxMessage.query.filter(
                FacebookInboxMessage.organization_id == organization_id,
                FacebookInboxMessage.page_id.in_(page_ids),
            ).count() == 4
    finally:
        with app.app_context():
            ApiToken.query.filter_by(token=api_token).delete(
                synchronize_session=False,
            )
            FacebookInboxMessage.query.filter(
                FacebookInboxMessage.organization_id == organization_id,
                FacebookInboxMessage.page_id.in_(page_ids),
            ).delete(synchronize_session=False)
            FacebookInboxConversation.query.filter(
                FacebookInboxConversation.organization_id == organization_id,
                FacebookInboxConversation.page_id.in_(page_ids),
            ).delete(synchronize_session=False)
            FacebookInboxPage.query.filter(
                FacebookInboxPage.organization_id == organization_id,
                FacebookInboxPage.page_id.in_(page_ids),
            ).delete(synchronize_session=False)
            customer = db.session.get(Customer, customer_id)
            if customer:
                db.session.delete(customer)
            db.session.commit()


def test_facebook_inbox_keeps_canonical_identity_for_multiple_threads():
    suffix = uuid.uuid4().hex
    page_id = f'MULTI_THREAD_PAGE_{suffix}'
    primary_conversation_id = f'MULTI_THREAD_PRIMARY_{suffix}'
    secondary_conversation_id = f'MULTI_THREAD_SECONDARY_{suffix}'
    primary_participant_id = f'MULTI_THREAD_PSID_A_{suffix}'
    secondary_participant_id = f'MULTI_THREAD_PSID_B_{suffix}'
    with app.app_context():
        organization_id = default_organization_id()
        customer = Customer(
            organization_id=organization_id,
            name=f'Multi-thread customer {suffix}',
            facebook_id=primary_participant_id,
            conversation_id=primary_conversation_id,
            phone='0901234567',
            phone_source_page_id=page_id,
            source='facebook',
        )
        db.session.add(customer)
        db.session.flush()
        customer_id = customer.id
        db.session.add_all([
            FacebookInboxConversation(
                organization_id=organization_id,
                page_id=page_id,
                page_name='Multi-thread page',
                conversation_id=primary_conversation_id,
                customer_id=customer_id,
                participant_id=primary_participant_id,
                participant_name='Primary identity',
            ),
            FacebookInboxConversation(
                organization_id=organization_id,
                page_id=page_id,
                page_name='Multi-thread page',
                conversation_id=secondary_conversation_id,
                customer_id=customer_id,
                participant_id=secondary_participant_id,
                participant_name='Secondary identity',
            ),
        ])
        db.session.commit()

    try:
        page = {'id': page_id, 'name': 'Multi-thread page'}
        with app.app_context():
            for conversation_id, participant_id in (
                (primary_conversation_id, primary_participant_id),
                (secondary_conversation_id, secondary_participant_id),
                (primary_conversation_id, primary_participant_id),
                (secondary_conversation_id, secondary_participant_id),
            ):
                upsert_facebook_inbox_conversation(
                    organization_id,
                    page,
                    {
                        'id': conversation_id,
                        'participants': {'data': [
                            {'id': page_id, 'name': 'Multi-thread page'},
                            {'id': participant_id, 'name': 'Customer'},
                        ]},
                        'messages': {'data': []},
                    },
                )
            saved_customer = db.session.get(Customer, customer_id)
            assert saved_customer.facebook_id == primary_participant_id
            assert saved_customer.conversation_id == primary_conversation_id
            assert Notification.query.filter_by(
                customer_id=customer_id,
                event_type='customer_updated',
            ).count() == 0
    finally:
        with app.app_context():
            FacebookInboxConversation.query.filter_by(
                organization_id=organization_id,
                page_id=page_id,
            ).delete(synchronize_session=False)
            Notification.query.filter_by(customer_id=customer_id).delete(
                synchronize_session=False,
            )
            customer = db.session.get(Customer, customer_id)
            if customer:
                db.session.delete(customer)
            db.session.commit()


def test_sales_only_see_assigned_facebook_conversations_and_admin_can_assign():
    fixture = create_inbox_fixture()
    try:
        admin_client = login_admin(app.test_client())
        token = csrf_token(admin_client, '/customers')
        assigned = admin_client.patch(
            f"/api/messenger/conversations/{fixture['conversation_id']}",
            json={'assigned_user_id': fixture['sales_id']},
            headers={'X-CSRF-Token': token},
        )
        assert assigned.status_code == 200

        sales_client = app.test_client()
        response = sales_client.post(
            '/login',
            data={
                'username': fixture['sales_username'],
                'password': 'SalesPass123!',
            },
        )
        assert response.status_code == 302
        visible = sales_client.get('/api/messenger/conversations')
        assert visible.status_code == 200
        assert [
            item['id'] for item in visible.json['conversations']
        ] == [fixture['conversation_id']]

        forbidden = sales_client.patch(
            f"/api/messenger/conversations/{fixture['conversation_id']}",
            json={'assigned_user_id': None},
            headers={'X-CSRF-Token': csrf_token(sales_client, '/customers')},
        )
        assert forbidden.status_code == 403
    finally:
        cleanup_inbox_fixture(fixture)


def test_facebook_webhook_verifies_signature_and_deduplicates_messages(monkeypatch):
    fixture = create_inbox_fixture()
    suffix = uuid.uuid4().hex
    app_secret = f'app-secret-{suffix}'
    verify_token = f'verify-token-{suffix}'
    with app.app_context():
        page = FacebookInboxPage.query.filter_by(
            organization_id=fixture['organization_id'],
            page_id=fixture['page_id'],
        ).one()
        page.assigned_user_id = fixture['sales_id']
        db.session.commit()
    monkeypatch.setenv('FACEBOOK_APP_SECRET', app_secret)
    monkeypatch.setenv('FACEBOOK_WEBHOOK_VERIFY_TOKEN', verify_token)

    client = app.test_client()
    try:
        verified = client.get(
            '/webhooks/facebook',
            query_string={
                'hub.mode': 'subscribe',
                'hub.verify_token': verify_token,
                'hub.challenge': 'challenge-123',
            },
        )
        assert verified.status_code == 200
        assert verified.get_data(as_text=True) == 'challenge-123'

        body = json.dumps({
            'object': 'page',
            'entry': [{
                'id': fixture['page_id'],
                'messaging': [{
                    'sender': {'id': fixture['participant_id']},
                    'recipient': {'id': fixture['page_id']},
                    'timestamp': 1767323045000,
                    'message': {
                        'mid': f'WEBHOOK_MESSAGE_{suffix}',
                        'text': 'Khách vừa gửi tin, SĐT 0902222333',
                    },
                }],
            }],
        }, separators=(',', ':')).encode('utf-8')
        signature = 'sha256=' + hmac.new(
            app_secret.encode('utf-8'), body, hashlib.sha256,
        ).hexdigest()

        first = client.post(
            '/webhooks/facebook',
            data=body,
            content_type='application/json',
            headers={'X-Hub-Signature-256': signature},
        )
        duplicate = client.post(
            '/webhooks/facebook',
            data=body,
            content_type='application/json',
            headers={'X-Hub-Signature-256': signature},
        )
        assert first.status_code == 200
        assert duplicate.status_code == 200
        with app.app_context():
            message_count = FacebookInboxMessage.query.filter_by(
                organization_id=fixture['organization_id'],
                page_id=fixture['page_id'],
                external_message_id=f'WEBHOOK_MESSAGE_{suffix}',
            ).count()
            conversation = db.session.get(
                FacebookInboxConversation, fixture['conversation_id'],
            )
            customer = db.session.get(Customer, fixture['customer_id'])
            assert message_count == 1
            assert conversation.is_unread is True
            assert conversation.last_message_text == 'Khách vừa gửi tin, SĐT 0902222333'
            assert customer.assigned_user_id == fixture['sales_id']
            assert customer.phone == '0902222333'
            assert customer.phone_source_page_id == fixture['page_id']
    finally:
        with app.app_context():
            FacebookInboxMessage.query.filter(
                FacebookInboxMessage.external_message_id.like('WEBHOOK_MESSAGE_%'),
                FacebookInboxMessage.page_id == fixture['page_id'],
            ).delete(synchronize_session=False)
            conversation = db.session.get(
                FacebookInboxConversation, fixture['conversation_id'],
            )
            if conversation:
                conversation.is_unread = False
                conversation.last_message_text = 'Xin chào'
            db.session.commit()
        cleanup_inbox_fixture(fixture)


def test_page_sales_assignment_updates_matching_customers_and_future_imports():
    fixture = create_inbox_fixture()
    suffix = uuid.uuid4().hex
    target_page_name = f'Target Page {suffix}'
    similar_page_id = f'SIMILAR_PAGE_{suffix}'
    imported_target_id = f'ASSIGN_TARGET_{suffix}'
    imported_similar_id = f'ASSIGN_SIMILAR_{suffix}'
    cross_page_facebook_id = f'CROSS_PAGE_{suffix}'
    client = login_admin(app.test_client())
    similar_customer_id = None
    target_page_record_id = None
    try:
        with app.app_context():
            page = FacebookInboxPage.query.filter_by(
                organization_id=fixture['organization_id'],
                page_id=fixture['page_id'],
            ).one()
            page.page_name = target_page_name
            customer = db.session.get(Customer, fixture['customer_id'])
            customer.page_name = target_page_name
            similar_page = FacebookInboxPage(
                organization_id=fixture['organization_id'],
                page_id=similar_page_id,
                page_name=f'{target_page_name} Similar',
            )
            similar_customer = Customer(
                organization_id=fixture['organization_id'],
                name=f'Similar Page Customer {suffix}',
                facebook_id=imported_similar_id,
                phone='0902222333',
                page_name=similar_page.page_name,
                source='facebook',
            )
            cross_page_customer = Customer(
                organization_id=fixture['organization_id'],
                name=f'Cross Page Customer {suffix}',
                facebook_id=cross_page_facebook_id,
                phone='0901111222',
                page_name=target_page_name,
                phone_source_page_id=fixture['page_id'],
                phone_source_at=datetime(2026, 1, 1, 10, 0),
                assigned_user_id=fixture['sales_id'],
                auto_assigned_page_id=fixture['page_id'],
                source='facebook',
            )
            db.session.add_all([
                similar_page, similar_customer, cross_page_customer,
            ])
            db.session.commit()
            similar_customer_id = similar_customer.id
            target_page_record_id = page.id

        response = client.post(
            f'/messages/settings/pages/{fixture["page_id"]}/assignment',
            data={
                '_csrf_token': csrf_token(client, '/messages/settings'),
                'assigned_user_id': str(fixture['sales_id']),
            },
        )
        assert response.status_code == 302

        with app.app_context():
            target_customer = db.session.get(Customer, fixture['customer_id'])
            similar_customer = db.session.get(Customer, similar_customer_id)
            page = db.session.get(FacebookInboxPage, target_page_record_id)
            assert page.assigned_user_id == fixture['sales_id']
            assert target_customer.assigned_user_id == fixture['sales_id']
            assert target_customer.auto_assigned_page_id == fixture['page_id']
            assert similar_customer.assigned_user_id is None

            imported, updated = import_facebook_messages([
                {
                    'name': f'New Target Lead {suffix}',
                    'facebook_id': imported_target_id,
                    'conversation_id': f'TARGET_CONV_{suffix}',
                    'page_id': fixture['page_id'],
                    'page_name': target_page_name,
                    'phone': '0913333444',
                    'message': 'Xin chào',
                },
                {
                    'name': f'New Similar Lead {suffix}',
                    'facebook_id': imported_similar_id,
                    'conversation_id': f'SIMILAR_CONV_{suffix}',
                    'page_id': similar_page_id,
                    'page_name': f'{target_page_name} Similar',
                    'message': 'Xin chào',
                },
            ], page_sales_assignments=get_facebook_page_sales_assignments(
                fixture['organization_id'],
            ))
            assert (imported, updated) == (1, 1)
            target_import = Customer.query.filter_by(
                organization_id=fixture['organization_id'],
                facebook_id=imported_target_id,
            ).one()
            similar_import = Customer.query.filter_by(
                organization_id=fixture['organization_id'],
                facebook_id=imported_similar_id,
            ).one()
            assert target_import.assigned_user_id == fixture['sales_id']
            assert target_import.auto_assigned_page_id == fixture['page_id']
            assert similar_import.assigned_user_id is None

            imported, updated = import_facebook_messages([
                {
                    'name': f'Cross Page Customer {suffix}',
                    'facebook_id': cross_page_facebook_id,
                    'conversation_id': f'CROSS_PAGE_CONV_{suffix}',
                    'page_id': similar_page_id,
                    'page_name': f'{target_page_name} Similar',
                    'phone': '0987654321',
                    'phone_source_at': '2026-02-01T10:00:00',
                    'message': 'Số điện thoại 0987654321',
                },
            ], page_sales_assignments=get_facebook_page_sales_assignments(
                fixture['organization_id'],
            ))
            assert (imported, updated) == (0, 1)
            cross_page_customer = Customer.query.filter_by(
                organization_id=fixture['organization_id'],
                facebook_id=cross_page_facebook_id,
            ).one()
            assert cross_page_customer.phone == '0901111222'
            assert cross_page_customer.phone_source_page_id == fixture['page_id']
            assert cross_page_customer.phone_source_at == datetime(2026, 1, 1, 10, 0)
            assert cross_page_customer.page_name == target_page_name
            assert cross_page_customer.assigned_user_id == fixture['sales_id']
            assert cross_page_customer.auto_assigned_page_id == fixture['page_id']

            import_facebook_messages([
                {
                    'name': f'Cross Page Customer {suffix}',
                    'facebook_id': cross_page_facebook_id,
                    'conversation_id': f'OLDER_SIMILAR_CONV_{suffix}',
                    'page_id': similar_page_id,
                    'page_name': f'{target_page_name} Similar',
                    'phone': '0901111222',
                    'phone_source_at': '2025-12-15T10:00:00',
                    'message': 'Số điện thoại 0901111222',
                },
            ], page_sales_assignments=get_facebook_page_sales_assignments(
                fixture['organization_id'],
            ))
            db.session.refresh(cross_page_customer)
            assert cross_page_customer.phone == '0901111222'
            assert cross_page_customer.phone_source_page_id == similar_page_id
            assert cross_page_customer.phone_source_at == datetime(2025, 12, 15, 10, 0)
            assert cross_page_customer.page_name == f'{target_page_name} Similar'
            assert cross_page_customer.assigned_user_id is None
            assert cross_page_customer.auto_assigned_page_id is None

            import_facebook_messages([
                {
                    'name': f'Cross Page Customer {suffix}',
                    'facebook_id': cross_page_facebook_id,
                    'conversation_id': f'LATER_TARGET_CONV_{suffix}',
                    'page_id': fixture['page_id'],
                    'page_name': target_page_name,
                    'phone': '0901111222',
                    'phone_source_at': '2026-01-15T10:00:00',
                    'message': 'Số điện thoại 0901111222',
                },
            ], page_sales_assignments=get_facebook_page_sales_assignments(
                fixture['organization_id'],
            ))
            db.session.refresh(cross_page_customer)
            assert cross_page_customer.phone_source_page_id == similar_page_id
            assert cross_page_customer.phone_source_at == datetime(2025, 12, 15, 10, 0)
            assert cross_page_customer.assigned_user_id is None
            assert cross_page_customer.auto_assigned_page_id is None
    finally:
        with app.app_context():
            db.session.query(AuditLog).filter_by(
                resource_type='FacebookInboxPage',
                resource_id=str(target_page_record_id),
            ).delete(synchronize_session=False)
            Customer.query.filter(
                Customer.organization_id == fixture['organization_id'],
                Customer.facebook_id.in_([
                    imported_target_id, imported_similar_id,
                    cross_page_facebook_id,
                ]),
            ).delete(synchronize_session=False)
            if similar_customer_id:
                db.session.query(Customer).filter_by(
                    id=similar_customer_id,
                ).delete(synchronize_session=False)
            db.session.query(FacebookInboxPage).filter_by(
                organization_id=fixture['organization_id'],
                page_id=similar_page_id,
            ).delete(synchronize_session=False)
            db.session.commit()
        cleanup_inbox_fixture(fixture)


def test_facebook_inbox_page_assignment_migration_adds_legacy_column():
    from app import ensure_facebook_inbox_page_assignment_columns

    engine = create_engine('sqlite:///:memory:')
    try:
        with engine.begin() as connection:
            connection.execute(text('CREATE TABLE "user" (id INTEGER PRIMARY KEY)'))
            connection.execute(text(
                'CREATE TABLE facebook_inbox_page ('
                'id INTEGER PRIMARY KEY, organization_id INTEGER NOT NULL, '
                'page_id VARCHAR(100) NOT NULL, page_name VARCHAR(200) NOT NULL)'
            ))

        ensure_facebook_inbox_page_assignment_columns(engine)

        columns = {
            column['name']
            for column in inspect(engine).get_columns('facebook_inbox_page')
        }
        assert 'assigned_user_id' in columns
    finally:
        engine.dispose()


def test_facebook_inbox_conversation_history_migration_adds_legacy_column():
    from app import ensure_facebook_inbox_conversation_history_column

    engine = create_engine('sqlite:///:memory:')
    with engine.begin() as connection:
        connection.execute(text(
            'CREATE TABLE facebook_inbox_conversation (id INTEGER PRIMARY KEY)'
        ))

    ensure_facebook_inbox_conversation_history_column(engine)

    columns = {
        column['name']
        for column in inspect(engine).get_columns('facebook_inbox_conversation')
    }
    assert 'history_synced' in columns


def test_facebook_send_uses_server_token_and_persists_only_after_success(monkeypatch):
    fixture = create_inbox_fixture()
    token = f'private-token-{uuid.uuid4().hex}'
    captured = {}
    monkeypatch.setattr(
        'app.get_facebook_inbox_pages',
        lambda: [{
            'id': fixture['page_id'],
            'name': fixture['page_name'],
            'access_token': token,
        }],
    )

    def fake_send(endpoint, access_token, payload):
        captured['endpoint'] = endpoint
        captured['token'] = access_token
        captured['payload'] = payload
        return {'message_id': f'SENT_{uuid.uuid4().hex}'}

    monkeypatch.setattr('app.post_facebook_json', fake_send)
    client = login_admin(app.test_client())
    csrf = csrf_token(client, '/customers')
    try:
        sent = client.post(
            f"/api/messenger/conversations/{fixture['conversation_id']}/send",
            data={'message': 'Xin chào bạn'},
            headers={'X-CSRF-Token': csrf},
        )
        assert sent.status_code == 200
        assert sent.json['message_id'].startswith('SENT_')
        assert token not in sent.get_data(as_text=True)
        assert captured['endpoint'] == f"{fixture['page_id']}/messages"
        assert captured['token'] == token
        assert captured['payload']['recipient']['id'] == fixture['participant_id']
        with app.app_context():
            assert FacebookInboxMessage.query.filter_by(
                organization_id=fixture['organization_id'],
                page_id=fixture['page_id'],
                inbox_conversation_id=fixture['conversation_id'],
                direction='outgoing',
                message_text='Xin chào bạn',
            ).count() == 1
    finally:
        cleanup_inbox_fixture(fixture)


def test_facebook_send_failure_does_not_create_local_success(monkeypatch):
    fixture = create_inbox_fixture()
    monkeypatch.setattr(
        'app.get_facebook_inbox_pages',
        lambda: [{
            'id': fixture['page_id'],
            'name': fixture['page_name'],
            'access_token': 'test-token',
        }],
    )

    def failed_send(*args, **kwargs):
        raise ValueError('Token Facebook hết hạn.')

    monkeypatch.setattr('app.post_facebook_json', failed_send)
    client = login_admin(app.test_client())
    csrf = csrf_token(client, '/customers')
    try:
        response = client.post(
            f"/api/messenger/conversations/{fixture['conversation_id']}/send",
            data={'message': 'Tin không được gửi'},
            headers={'X-CSRF-Token': csrf},
        )
        assert response.status_code == 502
        assert 'hết hạn' in response.json['error']
        with app.app_context():
            assert FacebookInboxMessage.query.filter_by(
                inbox_conversation_id=fixture['conversation_id'],
                direction='outgoing',
            ).count() == 0
    finally:
        cleanup_inbox_fixture(fixture)


def test_facebook_secret_values_are_hidden_on_settings_and_edit_pages():
    suffix = uuid.uuid4().hex
    secret_value = f'private-app-secret-{suffix}'
    key = f'FACEBOOK_TEST_APP_SECRET_{suffix}'
    with app.app_context():
        setting = Setting(
            organization_id=default_organization_id(),
            key=key,
            value=secret_value,
        )
        db.session.add(setting)
        db.session.commit()
        setting_id = setting.id

    client = login_admin(app.test_client())
    try:
        settings_response = client.get('/settings')
        messenger_settings_response = client.get('/messages/settings')
        edit_response = client.get(f'/settings/{setting_id}/edit')
        assert settings_response.status_code == 200
        assert messenger_settings_response.status_code == 200
        assert edit_response.status_code == 200
        assert 'Meta App Secret' not in settings_response.get_data(as_text=True)
        assert 'Cấu hình webhook' in messenger_settings_response.get_data(as_text=True)
        assert secret_value not in settings_response.get_data(as_text=True)
        assert secret_value not in messenger_settings_response.get_data(as_text=True)
        assert secret_value not in edit_response.get_data(as_text=True)

        updated = client.post(
            f'/settings/{setting_id}/edit',
            data={
                'value': '',
                'description': 'hidden',
                '_csrf_token': csrf_token(client, '/settings'),
            },
        )
        assert updated.status_code == 302
        with app.app_context():
            persisted = db.session.get(Setting, setting_id)
            assert persisted.value == secret_value
    finally:
        with app.app_context():
            db.session.query(Setting).filter_by(id=setting_id).delete(
                synchronize_session=False,
            )
            db.session.commit()


def test_facebook_inbox_sync_requires_csrf():
    client = login_admin(app.test_client())
    response = client.post('/api/messenger/sync', json={})
    assert response.status_code == 400
    assert 'CSRF' in response.get_data(as_text=True)


def test_facebook_inbox_rejects_non_object_json_payloads():
    fixture = create_inbox_fixture()
    client = login_admin(app.test_client())
    csrf = csrf_token(client, '/customers')
    try:
        sync_response = client.post(
            '/api/messenger/sync',
            json=['unexpected'],
            headers={'X-CSRF-Token': csrf},
        )
        update_response = client.patch(
            f"/api/messenger/conversations/{fixture['conversation_id']}",
            json=['unexpected'],
            headers={'X-CSRF-Token': csrf},
        )
        assert sync_response.status_code == 400
        assert update_response.status_code == 400
    finally:
        cleanup_inbox_fixture(fixture)


def test_opening_thread_does_not_clear_unread_until_explicitly_marked_read():
    fixture = create_inbox_fixture()
    with app.app_context():
        conversation = db.session.get(
            FacebookInboxConversation, fixture['conversation_id'],
        )
        conversation.is_unread = True
        db.session.commit()
    client = login_admin(app.test_client())
    csrf = csrf_token(client, '/customers')
    try:
        opened = client.get(
            f"/api/messenger/conversations/{fixture['conversation_id']}",
        )
        assert opened.json['conversation']['is_unread'] is True
        with app.app_context():
            assert db.session.get(
                FacebookInboxConversation, fixture['conversation_id'],
            ).is_unread is True

        marked = client.patch(
            f"/api/messenger/conversations/{fixture['conversation_id']}",
            json={'is_unread': False},
            headers={'X-CSRF-Token': csrf},
        )
        assert marked.status_code == 200
        assert marked.json['conversation']['is_unread'] is False
    finally:
        cleanup_inbox_fixture(fixture)



def test_customer_region_normalizes_common_vietnamese_places():
    assert extract_location('Em đang ở Gia Viễn') == 'Gia Viễn, Ninh Bình'
    assert extract_location('Tôi sống ở Củ Chi') == 'Củ Chi, TP.HCM'
    assert extract_location('Mình ở Biên Hòa') == 'Biên Hòa, Đồng Nai'
    assert extract_location('Tôi ở Hà Nội') == 'Hà Nội'
    assert normalize_location_name('Ung Hoa') == 'Ứng Hòa, Hà Nội'


def test_region_backfill_only_updates_blank_location():
    customer = Customer(name='Blank region customer', location='')
    assert persist_customer_region_if_blank(customer, 'Gia Viễn') is True
    assert customer.location == 'Gia Viễn, Ninh Bình'


def test_region_backfill_never_overwrites_existing_location():
    customer = Customer(name='Manual region customer', location='Khách xác nhận: Hà Nội')
    original_name = customer.name
    assert persist_customer_region_if_blank(customer, 'Gia Viễn, Ninh Bình') is False
    assert customer.location == 'Khách xác nhận: Hà Nội'
    assert customer.name == original_name


def test_region_backfill_ignores_empty_or_unknown_location():
    customer = Customer(name='Unknown region customer', location=None)
    assert persist_customer_region_if_blank(customer, '') is False
    assert customer.location is None



def test_region_scan_resumes_when_customers_remain_after_cursor():
    from app import should_restart_customer_region_scan

    assert should_restart_customer_region_scan(25, 80) is False


def test_region_scan_retries_skipped_customers_after_reaching_end():
    from app import should_restart_customer_region_scan

    assert should_restart_customer_region_scan(0, 12) is True
    assert should_restart_customer_region_scan(0, 0) is False
