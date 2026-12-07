import uuid

from app import Customer, Order, OrderItem, app, db, default_organization_id
from auth_helpers import login_admin


def test_orders_list_keeps_order_actions_visible_on_small_screens():
    order_code = f'UI-ORDER-{uuid.uuid4().hex[:30]}'
    with app.app_context():
        customer = Customer(
            name='Responsive Order Customer',
            organization_id=default_organization_id(),
            source='manual',
        )
        db.session.add(customer)
        db.session.flush()
        order = Order(
            organization_id=default_organization_id(),
            customer_id=customer.id,
            code=order_code,
            total_amount=25000,
            status='Mới',
        )
        order.items.append(OrderItem(
            product_name='Test product',
            quantity=1,
            unit_price=25000,
        ))
        db.session.add(order)
        db.session.commit()
        order_id = order.id

    try:
        client = login_admin(app.test_client())
        response = client.get('/orders')
        html = response.get_data(as_text=True)
        document = client.get(f'/orders/{order_id}')
        document_html = document.get_data(as_text=True)

        assert response.status_code == 200
        assert document.status_code == 200
        assert 'order-list-mobile d-md-none' in html
        assert 'orders-table-scroll d-none d-md-block' in html
        assert 'orders-action-column' in html
        assert 'navbar-expand-xxl' in html
        assert '.topbar .navbar-nav .nav-link' in html
        assert '.topbar {\n        position: relative;\n        z-index: 1030;' in document_html
        assert 'white-space: nowrap;' in html
        assert f'href="/orders/{order_id}">Mở đơn</a>' in html
        assert f'id="mobile-order-status-{order_id}"' in html
        assert 'id="copy-order-image"' in document_html
        assert 'id="order-document-image"' in document_html
        assert '/static/vendor/html2canvas.min.js' in document_html
        assert '/static/js/order_image_copy.js?v=2' in document_html
    finally:
        with app.app_context():
            order = Order.query.filter_by(code=order_code).first()
            if order:
                db.session.delete(order)
            Customer.query.filter_by(name='Responsive Order Customer').delete()
            db.session.commit()
