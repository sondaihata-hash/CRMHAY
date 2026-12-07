import io
import uuid
from unittest.mock import patch

from app import (
    Customer,
    ORDER_COMPANY_ADDRESSES_SETTING_KEY,
    ORDER_COMPANY_LEGACY_ADDRESS_SETTING_KEY,
    ORDER_COMPANY_SETTING_KEYS,
    Order,
    Setting,
    User,
    app,
    db,
)
from auth_helpers import csrf_token, login_admin


def test_admin_can_update_company_information_shown_on_orders():
    suffix = uuid.uuid4().hex[:12]
    client = login_admin(app.test_client())
    profile = {
        'company_name': f'Company {suffix}',
        'company_addresses': [
            {'label': 'Trụ sở chính', 'address': f'Address {suffix}'},
            {'label': 'Chi nhánh', 'address': f'Branch {suffix}'},
        ],
        'company_bank_account': f'Account {suffix}',
        'company_phone': f'Phone {suffix}',
        'company_tax_id': f'Tax ID {suffix}',
    }

    with app.app_context():
        admin = User.query.filter_by(username='test_admin').first()
        assert admin
        organization_id = admin.organization_id
        previous_settings = {}
        setting_keys = [
            *ORDER_COMPANY_SETTING_KEYS.values(),
            ORDER_COMPANY_ADDRESSES_SETTING_KEY,
            ORDER_COMPANY_LEGACY_ADDRESS_SETTING_KEY,
        ]
        for key in setting_keys:
            setting = Setting.query.filter_by(
                organization_id=organization_id,
                key=key,
            ).first()
            previous_settings[key] = (
                (setting.value, setting.description) if setting else None
            )
        customer = Customer(
            name=f'Order company customer {suffix}',
            organization_id=organization_id,
        )
        db.session.add(customer)
        db.session.flush()
        order = Order(
            organization_id=organization_id,
            customer_id=customer.id,
            code=f'ORDER-COMPANY-{suffix}',
            total_amount=1000,
            status='Mới',
        )
        db.session.add(order)
        db.session.commit()
        customer_id, order_id = customer.id, order.id

    try:
        response = client.post(
            '/settings/order-company',
            data={
                'company_name': profile['company_name'],
                'company_bank_account': profile['company_bank_account'],
                'company_phone': profile['company_phone'],
                'company_tax_id': profile['company_tax_id'],
                'address_label': [address['label'] for address in profile['company_addresses']],
                'address_value': [address['address'] for address in profile['company_addresses']],
                '_csrf_token': csrf_token(client, '/settings'),
            },
        )
        assert response.status_code == 302

        settings_page = client.get('/settings').get_data(as_text=True)
        order_form = client.get(
            f'/orders/create/{customer_id}',
        ).get_data(as_text=True)
        order_document = client.get(
            f'/orders/{order_id}',
        ).get_data(as_text=True)
        for value in (
            profile['company_name'],
            profile['company_bank_account'],
            profile['company_phone'],
            profile['company_tax_id'],
            *(address['label'] for address in profile['company_addresses']),
            *(address['address'] for address in profile['company_addresses']),
        ):
            assert value in settings_page
            assert value in order_form
            assert value in order_document
        assert 'id="add-company-address"' in settings_page
        assert ORDER_COMPANY_ADDRESSES_SETTING_KEY not in settings_page

        with patch(
            'order_pdf.build_order_pdf',
            return_value=io.BytesIO(b'%PDF-test'),
        ) as build_pdf:
            pdf_response = client.get(f'/orders/{order_id}/export.pdf')
        assert pdf_response.status_code == 200
        assert build_pdf.call_args.args[1] == profile
    finally:
        with app.app_context():
            order = db.session.get(Order, order_id)
            if order:
                db.session.delete(order)
            customer = db.session.get(Customer, customer_id)
            if customer:
                db.session.delete(customer)
            for key, previous_value in previous_settings.items():
                setting = Setting.query.filter_by(
                    organization_id=organization_id,
                    key=key,
                ).first()
                if previous_value is None:
                    if setting:
                        db.session.delete(setting)
                elif setting:
                    setting.value, setting.description = previous_value
                else:
                    db.session.add(Setting(
                        organization_id=organization_id,
                        key=key,
                        value=previous_value[0],
                        description=previous_value[1],
                    ))
            db.session.commit()
