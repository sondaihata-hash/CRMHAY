import json
import uuid

import app as app_module
from app import (
    Customer, Notification, Order, OrderItem, OrderPayment, User, app, db,
    default_organization_id,
)
from auth_helpers import csrf_token, login_admin


def _create_order(paid_amount=20000, deposit_amount=0):
    suffix = uuid.uuid4().hex[:12]
    with app.app_context():
        admin = User.query.filter_by(username='test_admin').first()
        customer = Customer(
            name=f'Payment test {suffix}',
            organization_id=admin.organization_id if admin else default_organization_id(),
            source='manual',
        )
        db.session.add(customer)
        db.session.flush()
        order = Order(
            organization_id=customer.organization_id,
            customer_id=customer.id,
            code=f'PAY-{suffix}',
            total_amount=100000,
            deposit_amount=deposit_amount,
            paid_amount=paid_amount,
            status='Mới',
            discount_amount=0,
            vat_amount=0,
        )
        order.items.append(OrderItem(
            product_code='PAY-001',
            product_name='Payment test product',
            quantity=1,
            unit_price=100000,
        ))
        db.session.add(order)
        db.session.commit()
        return customer.id, order.id


def _cleanup_order(order_id, customer_id):
    with app.app_context():
        OrderPayment.query.filter_by(order_id=order_id).delete()
        order = db.session.get(Order, order_id)
        if order:
            db.session.delete(order)
        customer = db.session.get(Customer, customer_id)
        if customer:
            db.session.delete(customer)
        db.session.commit()


class _FakePayOSResponse:
    def __init__(self, content):
        self.content = content

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        return False

    def read(self):
        return self.content


def test_order_payment_creates_payos_qr_and_public_payment_page(monkeypatch):
    monkeypatch.setenv('PAYOS_CLIENT_ID', 'test-client')
    monkeypatch.setenv('PAYOS_API_KEY', 'test-api-key')
    monkeypatch.setenv('PAYOS_WEBHOOK_SECRET', 'test-checksum-secret')
    captured = {}

    def fake_urlopen(request, timeout):
        captured['request'] = request
        captured['timeout'] = timeout
        return _FakePayOSResponse(json.dumps({
            'code': '00',
            'data': {
                'checkoutUrl': 'https://payos.example/checkout',
                'qrCode': 'test-qr-payload',
            },
        }).encode())

    monkeypatch.setattr(app_module, 'urlopen', fake_urlopen)
    customer_id, order_id = _create_order()
    client = login_admin(app.test_client())
    try:
        token = csrf_token(client, f'/orders/{order_id}')
        response = client.post(
            f'/orders/{order_id}/payment/payos',
            data={'_csrf_token': token},
        )
        assert response.status_code == 302
        assert captured['timeout'] == 15
        request_payload = json.loads(captured['request'].data.decode())
        assert request_payload['amount'] == 80000
        assert request_payload['signature'] == app_module._payos_signature(
            {key: value for key, value in request_payload.items() if key != 'signature'},
            'test-checksum-secret',
        )

        with app.app_context():
            payment = OrderPayment.query.filter_by(order_id=order_id).one()
            assert payment.status == 'pending'
            assert payment.payment_method == 'payos'
            assert payment.installment == 'full'
            assert payment.amount == 80000
            assert payment.checkout_url == 'https://payos.example/checkout'
            payment_token = payment.public_token

        public_response = app.test_client().get(f'/payment/order/{payment_token}')
        assert public_response.status_code == 200
        public_html = public_response.get_data(as_text=True)
        assert 'test-qr-payload' not in public_html
        assert 'Tiếp tục thanh toán PayOS' in public_html
        assert 'data:image/svg+xml;base64,' in public_html
    finally:
        _cleanup_order(order_id, customer_id)


def test_payos_collects_deposit_before_the_remaining_balance(monkeypatch):
    monkeypatch.setenv('PAYOS_CLIENT_ID', 'test-client')
    monkeypatch.setenv('PAYOS_API_KEY', 'test-api-key')
    monkeypatch.setenv('PAYOS_WEBHOOK_SECRET', 'test-checksum-secret')
    requests = []

    def fake_urlopen(request, timeout):
        requests.append(json.loads(request.data.decode()))
        return _FakePayOSResponse(json.dumps({
            'code': '00',
            'data': {
                'checkoutUrl': 'https://payos.example/checkout',
                'qrCode': 'test-qr-payload',
            },
        }).encode())

    monkeypatch.setattr(app_module, 'urlopen', fake_urlopen)
    customer_id, order_id = _create_order(paid_amount=0, deposit_amount=30000)
    client = login_admin(app.test_client())
    try:
        token = csrf_token(client, f'/orders/{order_id}')
        deposit_link = client.post(
            f'/orders/{order_id}/payment/payos',
            data={'_csrf_token': token},
        )
        assert deposit_link.status_code == 302
        assert requests[0]['amount'] == 30000

        with app.app_context():
            payment = OrderPayment.query.filter_by(order_id=order_id).one()
            deposit_order_code = payment.order_code
            assert payment.installment == 'deposit'
            assert payment.amount == 30000

        event_data = {'orderCode': deposit_order_code, 'amount': 30000}
        webhook = {
            'code': '00',
            'success': True,
            'data': event_data,
            'signature': app_module._payos_signature(
                event_data, 'test-checksum-secret',
            ),
        }
        accepted = app.test_client().post('/api/payos/webhook', json=webhook)
        assert accepted.status_code == 200

        with app.app_context():
            order = db.session.get(Order, order_id)
            payment = OrderPayment.query.filter_by(order_id=order_id).one()
            assert order.paid_amount == 30000
            assert payment.status == 'paid'

        balance_link = client.post(
            f'/orders/{order_id}/payment/payos',
            data={'_csrf_token': token},
        )
        assert balance_link.status_code == 302
        assert requests[1]['amount'] == 70000
        with app.app_context():
            payment = OrderPayment.query.filter_by(order_id=order_id).one()
            assert payment.status == 'pending'
            assert payment.installment == 'balance'
            assert payment.amount == 70000
            assert payment.order_code != deposit_order_code

        document = client.get(f'/orders/{order_id}')
        document_html = document.get_data(as_text=True)
        assert 'Đang chờ thanh toán phần còn lại' in document_html
        assert 'Tiền đặt cọc: 30,000 đ' in document_html
        assert 'Số tiền còn lại: 70,000 đ' in document_html
    finally:
        _cleanup_order(order_id, customer_id)


def test_payos_webhook_checks_signature_amount_and_is_idempotent(monkeypatch):
    secret = 'test-webhook-checksum'
    monkeypatch.setenv('PAYOS_WEBHOOK_SECRET', secret)
    login_admin(app.test_client())
    customer_id, order_id = _create_order()
    with app.app_context():
        payment = OrderPayment(
            order_id=order_id,
            organization_id=db.session.get(Order, order_id).organization_id,
            user_id=User.query.filter_by(username='test_admin').one().id,
            order_code=uuid.uuid4().int % 900000000 + 100000000,
            public_token=uuid.uuid4().hex,
            amount=80000,
            payment_method='payos',
            status='pending',
        )
        db.session.add(payment)
        db.session.commit()
        order_code = payment.order_code
        payment_id = payment.id

    client = app.test_client()
    try:
        event_data = {'orderCode': order_code, 'amount': 80000}
        invalid_signature = {
            'code': '00',
            'success': True,
            'data': event_data,
            'signature': 'invalid',
        }
        rejected = client.post('/api/payos/webhook', json=invalid_signature)
        assert rejected.status_code == 403

        wrong_amount_data = {'orderCode': order_code, 'amount': 79999}
        wrong_amount = {
            'code': '00',
            'success': True,
            'data': wrong_amount_data,
            'signature': app_module._payos_signature(wrong_amount_data, secret),
        }
        rejected_amount = client.post('/api/payos/webhook', json=wrong_amount)
        assert rejected_amount.status_code == 400

        unknown_order_code = uuid.uuid4().int % 900000000 + 100000000
        unknown_event_data = {'orderCode': unknown_order_code, 'amount': 80000}
        unknown_event = {
            'code': '00',
            'success': True,
            'data': unknown_event_data,
            'signature': app_module._payos_signature(unknown_event_data, secret),
        }
        ignored_unknown = client.post('/api/payos/webhook', json=unknown_event)
        assert ignored_unknown.status_code == 200
        assert ignored_unknown.json == {'code': '00', 'desc': 'ignored'}

        valid_event = {
            'code': '00',
            'success': True,
            'data': event_data,
            'signature': app_module._payos_signature(event_data, secret),
        }
        accepted = client.post('/api/payos/webhook', json=valid_event)
        duplicate = client.post('/api/payos/webhook', json=valid_event)
        assert accepted.status_code == 200
        assert duplicate.status_code == 200
        with app.app_context():
            payment = db.session.get(OrderPayment, payment_id)
            order = db.session.get(Order, order_id)
            assert payment.status == 'paid'
            assert order.paid_amount == 100000
            assert Notification.query.filter_by(
                customer_id=customer_id,
                recipient_user_id=User.query.filter_by(username='test_admin').one().id,
                event_type='payment_success',
            ).count() == 1
    finally:
        _cleanup_order(order_id, customer_id)


def test_editing_order_cancels_pending_payos_link_and_keeps_payment_history(monkeypatch):
    monkeypatch.setenv('PAYOS_CLIENT_ID', 'test-client')
    monkeypatch.setenv('PAYOS_API_KEY', 'test-api-key')
    monkeypatch.setenv('PAYOS_WEBHOOK_SECRET', 'test-checksum-secret')
    captured = {}

    def fake_urlopen(request, timeout):
        captured['request'] = request
        return _FakePayOSResponse(json.dumps({
            'code': '00',
            'data': {'status': 'CANCELLED'},
        }).encode())

    monkeypatch.setattr(app_module, 'urlopen', fake_urlopen)
    customer_id, order_id = _create_order()
    client = login_admin(app.test_client())
    try:
        with app.app_context():
            order = db.session.get(Order, order_id)
            payment = OrderPayment(
                order_id=order.id,
                organization_id=order.organization_id,
                user_id=User.query.filter_by(username='test_admin').one().id,
                order_code=uuid.uuid4().int % 900000000 + 100000000,
                public_token=uuid.uuid4().hex,
                amount=80000,
                payment_method='payos',
                status='pending',
                checkout_url='https://payos.example/old-link',
            )
            db.session.add(payment)
            db.session.commit()
            payment_id = payment.id
            payment_code = payment.order_code

        token = csrf_token(client, f'/orders/{order_id}/edit')
        edited = client.post(
            f'/orders/{order_id}/edit',
            data={
                '_csrf_token': token,
                'status': 'Mới',
                'delivery_address': '',
                'discount_percentage': '0',
                'vat_amount': '0',
                'paid_amount': '20000',
                'note': '',
                'payment_details': '',
                'product_code': ['PAY-001'],
                'product_name': ['Payment test product'],
                'unit': [''],
                'quantity': ['1'],
                'unit_price': ['90000'],
            },
        )
        assert edited.status_code == 302
        assert captured['request'].get_method() == 'POST'
        assert captured['request'].full_url.endswith(
            f'/v2/payment-requests/{payment_code}/cancel'
        )
        with app.app_context():
            assert db.session.get(OrderPayment, payment_id).status == 'cancelled'

        token = csrf_token(client, f'/orders/{order_id}')
        deleted = client.post(
            f'/orders/{order_id}/delete',
            data={'_csrf_token': token},
        )
        assert deleted.status_code == 302
        with app.app_context():
            assert db.session.get(Order, order_id) is not None
            assert db.session.get(OrderPayment, payment_id) is not None
    finally:
        _cleanup_order(order_id, customer_id)


def test_manual_payment_update_invalidates_pending_payos_link():
    customer_id, order_id = _create_order()
    client = login_admin(app.test_client())
    try:
        with app.app_context():
            order = db.session.get(Order, order_id)
            payment = OrderPayment(
                order_id=order.id,
                organization_id=order.organization_id,
                user_id=User.query.filter_by(username='test_admin').one().id,
                order_code=uuid.uuid4().int % 900000000 + 100000000,
                public_token=uuid.uuid4().hex,
                amount=80000,
                payment_method='payos',
                status='pending',
            )
            db.session.add(payment)
            db.session.commit()
            payment_id = payment.id

        token = csrf_token(client, f'/orders/{order_id}')
        response = client.post(
            f'/orders/{order_id}/payment',
            data={'_csrf_token': token, 'paid_amount': '30000'},
        )
        assert response.status_code == 302
        with app.app_context():
            assert db.session.get(OrderPayment, payment_id).status == 'cancelled'
            assert db.session.get(Order, order_id).paid_amount == 30000
            assert Notification.query.filter_by(
                customer_id=customer_id,
                recipient_user_id=User.query.filter_by(username='test_admin').one().id,
                event_type='deposit_success',
            ).count() == 1
    finally:
        _cleanup_order(order_id, customer_id)
