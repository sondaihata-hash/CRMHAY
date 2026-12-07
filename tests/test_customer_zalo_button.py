import uuid

from app import Customer, SalesGroup, app, db
from auth_helpers import login_admin


def test_customer_list_contains_zalo_handoff_action():
    with app.app_context():
        customer = Customer(name='Button Test Customer')
        group = SalesGroup(name=f'Button Test Group {uuid.uuid4().hex}', zalo_url='https://zalo.me/g/button-test')
        db.session.add_all([customer, group])
        db.session.commit()

        response = login_admin(app.test_client()).get('/customers')
        html = response.get_data(as_text=True)

        assert response.status_code == 200
        assert 'Gửi Zalo' in html
        assert 'zaloHandoffModal' in html
        assert 'customer-zalo-button' in html
        assert 'onclick="openZaloHandoff' not in html
        assert 'window.location.href = data.destination_url' not in html
        assert 'window.location.assign(\'zalo://\')' in html
        assert 'zalo.me/g/button-test' not in html

        db.session.delete(group)
        db.session.delete(customer)
        db.session.commit()


def test_customer_list_is_paginated_and_keeps_filtered_counts():
    token = f'pagination-{uuid.uuid4().hex}'
    customer_names = [f'{token}-{index:02d}' for index in range(51)]
    with app.app_context():
        db.session.add_all([
            Customer(name=name, source='facebook' if index % 2 == 0 else 'manual')
            for index, name in enumerate(customer_names)
        ])
        db.session.commit()

    try:
        client = login_admin(app.test_client())
        first_page = client.get('/customers', query_string={'q': token})
        first_html = first_page.get_data(as_text=True)

        assert first_page.status_code == 200
        assert first_html.count('customer-zalo-button"') == 50
        assert '<div class="kpi-value">51</div>' in first_html
        assert '<div class="kpi-value">26</div>' in first_html
        assert 'page=2' in first_html

        second_page = client.get('/customers', query_string={'q': token, 'page': 2})
        second_html = second_page.get_data(as_text=True)

        assert second_page.status_code == 200
        assert second_html.count('customer-zalo-button"') == 1
        assert '<div class="kpi-value">51</div>' in second_html
        assert '<div class="kpi-value">26</div>' in second_html
    finally:
        with app.app_context():
            db.session.query(Customer).filter(
                Customer.name.in_(customer_names),
            ).delete(synchronize_session=False)
            db.session.commit()


def test_customer_detail_offers_manual_personal_zalo_lookup_for_phone():
    with app.app_context():
        customer = Customer(name='Personal Zalo Test Customer', phone='0987654321')
        db.session.add(customer)
        db.session.commit()
        customer_id = customer.id

        response = login_admin(app.test_client()).get(f'/customers/{customer_id}')
        html = response.get_data(as_text=True)

        assert response.status_code == 200
        assert 'Sao chép số & mở Zalo cá nhân' in html
        assert 'data-phone="0987654321"' in html
        assert 'dán số vào ô tìm kiếm' in html
        assert "window.location.assign('zalo://')" in html

        db.session.delete(customer)
        db.session.commit()


def test_customer_detail_hides_personal_zalo_lookup_without_phone():
    with app.app_context():
        customer = Customer(name='No Phone Zalo Test Customer')
        db.session.add(customer)
        db.session.commit()
        customer_id = customer.id

        response = login_admin(app.test_client()).get(f'/customers/{customer_id}')
        html = response.get_data(as_text=True)

        assert response.status_code == 200
        assert 'id="copyPersonalZaloPhone"' not in html

        db.session.delete(customer)
        db.session.commit()