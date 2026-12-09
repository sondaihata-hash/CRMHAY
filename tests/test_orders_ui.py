from datetime import datetime, timedelta
import uuid

from app import Customer, Order, OrderItem, User, app, db, default_organization_id
from auth_helpers import login_admin


def test_order_list_filters_by_payment_state_and_shows_amount_received():
    suffix = uuid.uuid4().hex[:12]
    client = login_admin(app.test_client())

    with app.app_context():
        admin = User.query.filter_by(username='test_admin').one()
        organization_id = admin.organization_id or default_organization_id()
        customer = Customer(
            name=f'Payment filter customer {suffix}',
            organization_id=organization_id,
        )
        orders = [
            Order(
                organization_id=organization_id,
                customer=customer,
                code=f'PAY-{suffix}-UNPAID',
                total_amount=1000,
                paid_amount=0,
                status='Mới',
            ),
            Order(
                organization_id=organization_id,
                customer=customer,
                code=f'PAY-{suffix}-PARTIAL',
                total_amount=1000,
                paid_amount=500,
                status='Mới',
            ),
            Order(
                organization_id=organization_id,
                customer=customer,
                code=f'PAY-{suffix}-PAID',
                total_amount=1000,
                paid_amount=1000,
                status='Mới',
            ),
        ]
        db.session.add_all([customer, *orders])
        db.session.commit()
        customer_id = customer.id
        order_ids = [order.id for order in orders]

    try:
        partial_response = client.get('/orders?payment=partial')
        assert partial_response.status_code == 200
        partial_html = partial_response.get_data(as_text=True)
        assert f'PAY-{suffix}-PARTIAL' in partial_html
        assert f'PAY-{suffix}-UNPAID' not in partial_html
        assert f'PAY-{suffix}-PAID' not in partial_html
        assert 'Đã thu 500 đ' in partial_html
        assert 'Còn phải thu 500 đ' in partial_html

        paid_response = client.get('/orders?payment=paid')
        paid_html = paid_response.get_data(as_text=True)
        assert f'PAY-{suffix}-PAID' in paid_html
        assert f'PAY-{suffix}-PARTIAL' not in paid_html

        unpaid_response = client.get('/orders?payment=unpaid')
        unpaid_html = unpaid_response.get_data(as_text=True)
        assert f'PAY-{suffix}-UNPAID' in unpaid_html
        assert f'PAY-{suffix}-PARTIAL' not in unpaid_html
    finally:
        with app.app_context():
            for order_id in order_ids:
                order = db.session.get(Order, order_id)
                if order:
                    db.session.delete(order)
            customer = db.session.get(Customer, customer_id)
            if customer:
                db.session.delete(customer)
            db.session.commit()


def test_order_list_paginates_and_preserves_filters():
    suffix = uuid.uuid4().hex[:12]
    client = login_admin(app.test_client())

    with app.app_context():
        admin = User.query.filter_by(username='test_admin').one()
        organization_id = admin.organization_id or default_organization_id()
        customer = Customer(
            name=f'Order page customer {suffix}',
            organization_id=organization_id,
        )
        db.session.add(customer)
        db.session.flush()
        start = datetime.utcnow()
        orders = [
            Order(
                organization_id=organization_id,
                customer_id=customer.id,
                code=f'PAGE-{suffix}-{index:02d}',
                total_amount=1000,
                paid_amount=0,
                status='Mới',
                created_at=start - timedelta(minutes=index),
            )
            for index in range(51)
        ]
        db.session.add_all(orders)
        db.session.commit()
        customer_id = customer.id
        order_ids = [order.id for order in orders]

    try:
        first_response = client.get('/orders?payment=unpaid&page=1')
        assert first_response.status_code == 200
        first_html = first_response.get_data(as_text=True)
        assert 'Trang 1 /' in first_html
        assert 'payment=unpaid' in first_html

        second_response = client.get('/orders?payment=unpaid&page=2')
        assert second_response.status_code == 200
        second_html = second_response.get_data(as_text=True)
        assert 'Trang 2 /' in second_html
        assert f'PAGE-{suffix}-50' in second_html
    finally:
        with app.app_context():
            for order_id in order_ids:
                order = db.session.get(Order, order_id)
                if order:
                    db.session.delete(order)
            customer = db.session.get(Customer, customer_id)
            if customer:
                db.session.delete(customer)
            db.session.commit()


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
