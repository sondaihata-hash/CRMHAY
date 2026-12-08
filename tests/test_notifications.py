import uuid

from app import (
    AuditLog, Customer, Notification, User, add_customer_notification, app,
    db, default_organization_id, number_to_vietnamese_words,
)
from auth_helpers import csrf_token, login_admin
from werkzeug.security import generate_password_hash


def test_customer_create_and_update_notifications_are_persisted():
    client = login_admin(app.test_client())
    suffix = uuid.uuid4().hex
    name = f'Notification customer {suffix}'
    create_token = csrf_token(client, '/customers/add')
    response = client.post('/customers/add', data={
        '_csrf_token': create_token,
        'name': name,
        'phone': '0912345678',
        'email': '',
        'notes': '',
        'location': '',
        'tags': '',
    })
    assert response.status_code == 302

    with app.app_context():
        customer = Customer.query.filter_by(name=name).one()
        customer_id = customer.id
        admin_id = User.query.filter_by(username='test_admin').one().id
        initial = Notification.query.filter_by(
            customer_id=customer_id,
            recipient_user_id=admin_id,
            event_type='customer_created',
        ).one()
        notification_id = initial.id

    feed = client.get('/notifications')
    assert feed.status_code == 200
    assert any(item['id'] == notification_id for item in feed.json['notifications'])

    read_token = csrf_token(client, f'/customers/{customer_id}')
    marked_read = client.post(
        f'/notifications/{notification_id}/read',
        headers={'X-CSRF-Token': read_token},
    )
    assert marked_read.status_code == 200

    edit_url = f'/customers/{customer_id}/edit'
    edit_token = csrf_token(client, edit_url)
    edited = client.post(edit_url, data={
        '_csrf_token': edit_token,
        'name': f'{name} updated',
        'facebook_id': '',
        'email': '',
        'phone': '0912345678',
        'notes': '',
        'location': '',
        'tags': '',
    })
    assert edited.status_code == 302

    with app.app_context():
        created_notification = db.session.get(Notification, notification_id)
        assert created_notification.is_read is True
        updated_notification = Notification.query.filter_by(
            customer_id=customer_id,
            recipient_user_id=admin_id,
            event_type='customer_updated',
        ).one()
        assert 'updated' in updated_notification.message

    edit_token = csrf_token(client, edit_url)
    unchanged = client.post(edit_url, data={
        '_csrf_token': edit_token,
        'name': f'{name} updated',
        'facebook_id': '',
        'email': '',
        'phone': '0912345678',
        'notes': '',
        'location': '',
        'tags': '',
    })
    assert unchanged.status_code == 302
    with app.app_context():
        assert Notification.query.filter_by(
            customer_id=customer_id,
            recipient_user_id=admin_id,
            event_type='customer_updated',
        ).count() == 1
        db.session.delete(db.session.get(Customer, customer_id))
        db.session.commit()


def test_payment_notifications_include_vietnamese_speech_amount():
    client = login_admin(app.test_client())
    suffix = uuid.uuid4().hex
    name = f'Payment voice customer {suffix}'

    with app.app_context():
        customer = Customer(
            name=name,
            organization_id=default_organization_id(),
        )
        db.session.add(customer)
        db.session.flush()
        add_customer_notification(
            customer,
            'deposit_success',
            'Khách hàng đặt cọc thành công',
            f'{name} đã đặt cọc 1,005,000 đ cho đơn TEST-VOICE.',
            target_url='/orders/1',
        )
        add_customer_notification(
            customer,
            'payment_success',
            'Khách hàng thanh toán thành công',
            f'{name} đã thanh toán đủ đơn TEST-VOICE; ghi nhận thêm 12,345,000 đ.',
            target_url='/orders/1',
        )
        customer_id = customer.id
        db.session.commit()

    try:
        response = client.get('/notifications')
        assert response.status_code == 200
        announcements = {
            item['event_type']: item['speech_text']
            for item in response.json['notifications']
            if item['event_type'] in {'deposit_success', 'payment_success'}
        }
        assert announcements['deposit_success'].endswith(
            'Số tiền một triệu không trăm lẻ năm nghìn đồng.'
        )
        assert announcements['payment_success'].endswith(
            'Số tiền mười hai triệu ba trăm bốn mươi lăm nghìn đồng.'
        )
    finally:
        with app.app_context():
            db.session.delete(db.session.get(Customer, customer_id))
            db.session.commit()


def test_number_to_vietnamese_words_reads_money_groups_correctly():
    assert number_to_vietnamese_words(0) == 'không'
    assert number_to_vietnamese_words(101) == 'một trăm lẻ một'
    assert number_to_vietnamese_words(123456789) == (
        'một trăm hai mươi ba triệu bốn trăm năm mươi sáu nghìn '
        'bảy trăm tám mươi chín'
    )


def test_sales_only_receives_notifications_for_assigned_customers():
    suffix = uuid.uuid4().hex
    with app.app_context():
        organization_id = default_organization_id()
        assigned_sales = User(
            organization_id=organization_id,
            username=f'notify_assigned_{suffix}',
            password_hash=generate_password_hash('SalesPass123!'),
            role='sales',
        )
        other_sales = User(
            organization_id=organization_id,
            username=f'notify_other_{suffix}',
            password_hash=generate_password_hash('SalesPass123!'),
            role='sales',
        )
        db.session.add_all([assigned_sales, other_sales])
        db.session.flush()
        customer = Customer(
            organization_id=organization_id,
            name=f'Assigned notification customer {suffix}',
            assigned_user_id=assigned_sales.id,
        )
        db.session.add(customer)
        db.session.flush()
        add_customer_notification(
            customer,
            'customer_created',
            'Có khách hàng mới',
            f'{customer.name} vừa được thêm vào CRM.',
        )
        assigned_username = assigned_sales.username
        other_username = other_sales.username
        customer_id = customer.id
        db.session.commit()

    try:
        assigned_client = app.test_client()
        assert assigned_client.post('/login', data={
            'username': assigned_username,
            'password': 'SalesPass123!',
        }).status_code == 302
        assigned_feed = assigned_client.get('/notifications')
        assert assigned_feed.status_code == 200
        assert any(
            item['message'].startswith('Assigned notification customer')
            for item in assigned_feed.json['notifications']
        )

        other_client = app.test_client()
        assert other_client.post('/login', data={
            'username': other_username,
            'password': 'SalesPass123!',
        }).status_code == 302
        other_feed = other_client.get('/notifications')
        assert other_feed.status_code == 200
        assert not any(
            item['message'].startswith('Assigned notification customer')
            for item in other_feed.json['notifications']
        )
    finally:
        with app.app_context():
            db.session.delete(db.session.get(Customer, customer_id))
            test_user_ids = db.session.query(User.id).filter(
                User.username.in_([assigned_username, other_username]),
            )
            AuditLog.query.filter(
                AuditLog.actor_user_id.in_(test_user_ids),
            ).delete(synchronize_session=False)
            User.query.filter(User.username.in_([assigned_username, other_username])).delete(
                synchronize_session=False,
            )
            db.session.commit()
