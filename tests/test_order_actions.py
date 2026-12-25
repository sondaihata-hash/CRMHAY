import uuid

from app import (
    AuditLog, Customer, Order, OrderItem, OrderPayment, User, app, db,
    default_organization_id,
)
from auth_helpers import csrf_token, login_admin


def test_direct_order_matches_customer_by_phone_and_syncs_profile():
    suffix = uuid.uuid4().hex[:12]
    with app.app_context():
        admin = User.query.filter_by(username='test_admin').first()
        customer = Customer(
            name=f'Old order customer {suffix}',
            phone='+84 (901) 112-233',
            email='old@example.com',
            location='Old address',
            organization_id=admin.organization_id if admin else default_organization_id(),
            source='manual',
        )
        db.session.add(customer)
        db.session.commit()
        customer_id = customer.id

    client = login_admin(app.test_client())
    try:
        orders_page = client.get('/orders')
        assert orders_page.status_code == 200
        assert 'href="/orders/create"' in orders_page.get_data(as_text=True)

        form = client.get('/orders/create')
        assert form.status_code == 200
        form_html = form.get_data(as_text=True)
        assert 'name="customer_name"' in form_html
        assert 'name="customer_phone"' in form_html
        assert 'name="customer_email"' in form_html
        assert 'Tiền đặt cọc cần thanh toán' in form_html
        assert 'name="deposit_amount"' in form_html
        assert 'name="discount_percentage"' in form_html
        assert 'id="balanceAfterDeposit"' in form_html
        assert 'action="/orders/create"' in form_html

        response = client.post(
            '/orders/create',
            data={
                '_csrf_token': csrf_token(client, '/orders/create'),
                'customer_name': f'Updated order customer {suffix}',
                'customer_phone': '0901112233',
                'customer_email': 'new@example.com',
                'delivery_address': 'New address',
                'status': 'Mới',
                'discount_percentage': '10',
                'vat_amount': '0',
                'paid_amount': '0',
                'product_code': ['DIRECT-001'],
                'product_name': ['Direct order item'],
                'unit': ['Cái'],
                'quantity': ['2'],
                'unit_price': ['50000'],
            },
        )
        assert response.status_code == 302

        with app.app_context():
            saved_customer = db.session.get(Customer, customer_id)
            assert saved_customer.name == f'Updated order customer {suffix}'
            assert saved_customer.phone == '0901112233'
            assert saved_customer.email == 'new@example.com'
            assert saved_customer.location == 'New address'
            assert Customer.query.filter_by(
                organization_id=saved_customer.organization_id,
                phone='0901112233',
            ).count() == 1
            order = Order.query.filter_by(customer_id=customer_id).one()
            assert order.delivery_address == 'New address'
            assert order.discount_amount == 10000
            assert order.total_amount == 90000
            assert order.items[0].product_name == 'Direct order item'
    finally:
        with app.app_context():
            orders = Order.query.filter_by(customer_id=customer_id).all()
            resource_ids = [str(customer_id)] + [
                str(order.id) for order in orders
            ]
            for order in orders:
                db.session.delete(order)
            AuditLog.query.filter(
                db.or_(
                    db.and_(
                        AuditLog.resource_type == 'Customer',
                        AuditLog.resource_id == str(customer_id),
                    ),
                    db.and_(
                        AuditLog.resource_type == 'Order',
                        AuditLog.resource_id.in_(
                            resource_ids[1:],
                        ),
                    ),
                ),
            ).delete(synchronize_session=False)
            customer = db.session.get(Customer, customer_id)
            if customer:
                db.session.delete(customer)
            db.session.commit()


def test_direct_order_creates_customer_when_phone_is_new():
    suffix = uuid.uuid4().hex[:12]
    phone = '09' + str(uuid.uuid4().int % 100000000).zfill(8)
    client = login_admin(app.test_client())
    customer_id = None
    try:
        response = client.post(
            '/orders/create',
            data={
                '_csrf_token': csrf_token(client, '/orders/create'),
                'customer_name': f'New order customer {suffix}',
                'customer_phone': phone,
                'customer_email': '',
                'delivery_address': 'New customer address',
                'status': 'Mới',
                'discount_percentage': '0',
                'vat_amount': '0',
                'deposit_amount': '15000',
                'product_code': ['DIRECT-002'],
                'product_name': ['New customer item'],
                'unit': ['Cái'],
                'quantity': ['1'],
                'unit_price': ['75000'],
            },
        )
        assert response.status_code == 302

        with app.app_context():
            customer = Customer.query.filter_by(
                name=f'New order customer {suffix}',
            ).one()
            customer_id = customer.id
            assert customer.phone == phone
            assert customer.location == 'New customer address'
            order = Order.query.filter_by(customer_id=customer_id).one()
            assert order.total_amount == 75000
            assert order.deposit_amount == 15000
            assert order.paid_amount == 0
            order_id = order.id

        document = client.get(f'/orders/{order_id}')
        assert document.status_code == 200
        document_html = document.get_data(as_text=True)
        assert 'Tổng đơn hàng: 75,000 đ' in document_html
        assert 'Tiền đặt cọc: 15,000 đ' in document_html
        assert 'Số tiền còn lại: 60,000 đ' in document_html
        assert 'Đã thu:' not in document_html
        assert 'Công nợ còn lại:' not in document_html
        assert 'Còn lại sau đặt cọc:' not in document_html
    finally:
        with app.app_context():
            if customer_id:
                orders = Order.query.filter_by(customer_id=customer_id).all()
                resource_ids = [str(customer_id)] + [
                    str(order.id) for order in orders
                ]
                for order in orders:
                    db.session.delete(order)
                AuditLog.query.filter(
                    db.or_(
                        db.and_(
                            AuditLog.resource_type == 'Customer',
                            AuditLog.resource_id == str(customer_id),
                        ),
                        db.and_(
                            AuditLog.resource_type == 'Order',
                            AuditLog.resource_id.in_(
                                resource_ids[1:],
                            ),
                        ),
                    ),
                ).delete(synchronize_session=False)
                customer = db.session.get(Customer, customer_id)
                if customer:
                    db.session.delete(customer)
            db.session.commit()


def test_order_actions_edit_recreate_production_and_delete():
    suffix = uuid.uuid4().hex[:12]
    order_code = f'UI-ACTIONS-{suffix}'
    customer_name = f'Sensitive customer {suffix}'
    with app.app_context():
        admin = User.query.filter_by(username='test_admin').first()
        customer = Customer(
            name=customer_name,
            phone='0901234567',
            location='Sensitive delivery address',
            organization_id=admin.organization_id if admin else default_organization_id(),
            source='manual',
        )
        db.session.add(customer)
        db.session.flush()
        order = Order(
            organization_id=customer.organization_id,
            customer_id=customer.id,
            code=order_code,
            total_amount=200000,
            status='Mới',
            note='Finish color: blue',
            delivery_address='Sensitive delivery address',
            discount_amount=0,
            vat_amount=0,
        )
        order.items.append(OrderItem(
            product_code='SKU-001',
            product_name='Original product',
            unit='thùng',
            quantity=2,
            unit_price=100000,
        ))
        db.session.add(order)
        db.session.commit()
        customer_id, order_id = customer.id, order.id

    client = login_admin(app.test_client())
    copied_order_id = None
    try:
        detail = client.get(f'/orders/{order_id}')
        assert detail.status_code == 200
        detail_html = detail.get_data(as_text=True)
        assert f'/orders/{order_id}/delivery-slip' in detail_html
        assert 'In phiếu giao hàng' in detail_html
        assert f'/orders/{order_id}/edit' in detail_html
        assert f'/orders/{order_id}/recreate' in detail_html
        assert f'/orders/{order_id}/production' in detail_html
        assert f'/orders/{order_id}/delete' in detail_html

        with app.app_context():
            order = db.session.get(Order, order_id)
            admin = User.query.filter_by(username='test_admin').first()
            db.session.add(OrderPayment(
                order_id=order.id,
                organization_id=order.organization_id,
                user_id=admin.id,
                order_code=int('9' + str(uuid.uuid4().int % 100000000).zfill(8)),
                public_token=uuid.uuid4().hex,
                amount=200000,
                payment_method='payos',
                status='pending',
                installment='full',
                checkout_url='https://payos.example/test',
                qr_code='000201010211TEST_QR',
            ))
            db.session.commit()

        delivery_slip = client.get(f'/orders/{order_id}/delivery-slip')
        assert delivery_slip.status_code == 200
        delivery_html = delivery_slip.get_data(as_text=True)
        assert 'PHIẾU GIAO HÀNG' in delivery_html
        assert order_code in delivery_html
        assert customer_name in delivery_html
        assert 'Sensitive delivery address' in delivery_html
        assert 'Cần thu khi giao' in delivery_html
        assert 'Mã QR thanh toán PayOS' in delivery_html
        assert 'data:image/svg+xml;base64,' in delivery_html

        with app.app_context():
            payment = OrderPayment.query.filter_by(order_id=order_id).first()
            if payment:
                db.session.delete(payment)
            db.session.commit()

        edit_page = client.get(f'/orders/{order_id}/edit')
        edit_html = edit_page.get_data(as_text=True)
        assert edit_page.status_code == 200
        assert 'Tiền đặt cọc cần thanh toán' in edit_html
        assert 'Đã thu thực tế' in edit_html
        assert 'name="discount_percentage"' in edit_html
        assert 'id="edit-balance-due"' in edit_html

        recreate = client.get(f'/orders/{order_id}/recreate')
        assert recreate.status_code == 200
        recreate_html = recreate.get_data(as_text=True)
        assert 'name="discount_percentage"' in recreate_html
        assert 'name="product_code" value="SKU-001"' in recreate_html
        assert 'name="product_name" value="Original product"' in recreate_html
        assert 'name="deposit_amount"' in recreate_html

        token = csrf_token(client, f'/orders/{order_id}')
        production = client.post(
            f'/orders/{order_id}/production',
            data={'_csrf_token': token},
        )
        production_html = production.get_data(as_text=True)
        assert production.status_code == 200
        assert 'ĐƠN SẢN XUẤT' in production_html
        assert 'Original product' in production_html
        assert 'Finish color: blue' in production_html
        assert customer_name not in production_html
        assert '0901234567' not in production_html
        assert 'Sensitive delivery address' not in production_html

        edit_token = csrf_token(client, f'/orders/{order_id}/edit')
        edited = client.post(
            f'/orders/{order_id}/edit',
            data={
                '_csrf_token': edit_token,
                'status': 'Đã gửi sản xuất',
                'delivery_address': 'New delivery address',
                'discount_percentage': '10',
                'vat_amount': '5000',
                'paid_amount': '25000',
                'note': 'Updated production note',
                'payment_details': 'Bank transfer',
                'product_code': ['SKU-002'],
                'product_name': ['Updated product'],
                'unit': ['can'],
                'quantity': ['3'],
                'unit_price': ['50000'],
            },
        )
        assert edited.status_code == 302
        with app.app_context():
            saved_order = db.session.get(Order, order_id)
            assert saved_order.discount_amount == 15000
            assert saved_order.total_amount == 140000
            assert saved_order.paid_amount == 25000
            assert saved_order.status == 'Đang xử lý'
            assert saved_order.production_sent_at is None
            assert [(item.product_code, item.product_name, item.quantity) for item in saved_order.items] == [
                ('SKU-002', 'Updated product', 3),
            ]

        recreate = client.get(f'/orders/{order_id}/recreate')
        assert recreate.status_code == 200
        recreate_html = recreate.get_data(as_text=True)
        discount_field = recreate_html.split('name="discount_percentage"', 1)[1][:100]
        assert 'value="10.00"' in discount_field
        token = csrf_token(client, f'/orders/{order_id}/recreate')
        created = client.post(
            f'/orders/create/{customer_id}',
            data={
                '_csrf_token': token,
                'status': 'Mới',
                'delivery_address': 'New delivery address',
                'discount_percentage': '10',
                'vat_amount': '5000',
                'paid_amount': '0',
                'note': 'Updated production note',
                'payment_details': 'Bank transfer',
                'product_code': ['SKU-002'],
                'product_name': ['Updated product'],
                'unit': ['can'],
                'quantity': ['3'],
                'unit_price': ['50000'],
            },
        )
        assert created.status_code == 302
        with app.app_context():
            copied_order = Order.query.filter(
                Order.customer_id == customer_id,
                Order.id != order_id,
            ).one()
            copied_order_id = copied_order.id
            assert copied_order.code != order_code
            assert copied_order.status == 'Mới'
            assert copied_order.paid_amount == 0
            assert copied_order.discount_amount == 15000
            assert copied_order.total_amount == 140000

        token = csrf_token(client, f'/orders/{order_id}')
        deleted = client.post(
            f'/orders/{order_id}/delete',
            data={'_csrf_token': token},
        )
        assert deleted.status_code == 302
        with app.app_context():
            assert db.session.get(Order, order_id) is None
            assert db.session.get(Order, copied_order_id) is not None
    finally:
        with app.app_context():
            for candidate_id in (order_id, copied_order_id):
                if candidate_id:
                    candidate = db.session.get(Order, candidate_id)
                    if candidate:
                        db.session.delete(candidate)
            customer = db.session.get(Customer, customer_id)
            if customer:
                db.session.delete(customer)
            db.session.commit()
