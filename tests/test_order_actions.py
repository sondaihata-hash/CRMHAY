import uuid

from app import Customer, Order, OrderItem, User, app, db, default_organization_id
from auth_helpers import csrf_token, login_admin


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
        assert f'/orders/{order_id}/edit' in detail_html
        assert f'/orders/{order_id}/recreate' in detail_html
        assert f'/orders/{order_id}/production' in detail_html
        assert f'/orders/{order_id}/delete' in detail_html

        recreate = client.get(f'/orders/{order_id}/recreate')
        assert recreate.status_code == 200
        recreate_html = recreate.get_data(as_text=True)
        assert 'name="product_code" value="SKU-001"' in recreate_html
        assert 'name="product_name" value="Original product"' in recreate_html
        assert 'name="paid_amount" id="paid_amount" type="number" min="0" value="0"' in recreate_html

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
                'discount_amount': '10000',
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
            assert saved_order.total_amount == 145000
            assert saved_order.paid_amount == 25000
            assert saved_order.status == 'Đang xử lý'
            assert saved_order.production_sent_at is None
            assert [(item.product_code, item.product_name, item.quantity) for item in saved_order.items] == [
                ('SKU-002', 'Updated product', 3),
            ]

        token = csrf_token(client, f'/orders/{order_id}/recreate')
        created = client.post(
            f'/orders/create/{customer_id}',
            data={
                '_csrf_token': token,
                'status': 'Mới',
                'delivery_address': 'New delivery address',
                'discount_amount': '10000',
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
            assert copied_order.total_amount == 145000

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
