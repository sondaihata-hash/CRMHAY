import io
import re
import uuid
from types import SimpleNamespace

import pytest
from werkzeug.security import generate_password_hash

import app as crm
from app import (
    Customer,
    Order,
    OrderItem,
    SalesCostMapping,
    SalesProductCost,
    Setting,
    User,
    app,
    commission_sheet_location,
    db,
    order_commission_summary,
    calculate_order_commission_amount,
    calculate_order_commission_breakdown,
    match_commission_cost_rows,
    parse_commission_sheet_csv,
)
from auth_helpers import csrf_token, ensure_test_admin, login_admin


def test_cost_sheet_parser_handles_vietnamese_headers_units_and_grouping():
    imported = parse_commission_sheet_csv(
        'Nhân viên,Mã sản phẩm,Tên sản phẩm,ĐVT,Giá vốn\n'
        '0707866676,I431,Sơn đá IHATA,lon,223.441\n'
        '0707866676,I431,Sơn đá IHATA,thùng,931.000\n'
        '0707866676,IBT-01,Sơn hiệu ứng,thùng,\n'
    )

    assert imported['employees'] == {'0707866676'}
    assert imported['prices'] == {
        ('0707866676', 'I431', 'lon'): 223441,
        ('0707866676', 'I431', 'thung'): 931000,
    }
    assert imported['blank_cost_rows'] == 1


def test_cost_sheet_parser_preserves_package_size_as_part_of_unit():
    imported = parse_commission_sheet_csv(
        'Nhân viên,Mã sản phẩm,ĐVT,Giá vốn\n'
        '0707866676,I431,lon 5 kg,100\n'
        '0707866676,I431,lon 25kg,200\n'
    )

    assert imported['prices'] == {
        ('0707866676', 'I431', 'lon 5kg'): 100,
        ('0707866676', 'I431', 'lon 25kg'): 200,
    }


def test_cost_sheet_parser_rejects_incomplete_or_ambiguous_data():
    with pytest.raises(ValueError, match='Thiếu cột'):
        parse_commission_sheet_csv('Employee,Product\nA,I431\n')

    with pytest.raises(ValueError, match='giá vốn không hợp lệ'):
        parse_commission_sheet_csv(
            'Nhân viên,Mã sản phẩm,ĐVT,Giá vốn\nA,I431,lon,abc\n'
        )

    with pytest.raises(ValueError, match='giá vốn khác nhau'):
        parse_commission_sheet_csv(
            'Nhân viên,Mã sản phẩm,ĐVT,Giá vốn\n'
            'A,I431,lon,100\nA,I431,lon,200\n'
        )


def test_google_sheet_location_accepts_shared_sheet_link():
    assert commission_sheet_location(
        'https://docs.google.com/spreadsheets/d/'
        '1QBWxa8HaDVypQABLgBlIejoj3DLDwFJObRX2TR04u6s/'
        'edit?gid=27824048#gid=27824048'
    ) == ('1QBWxa8HaDVypQABLgBlIejoj3DLDwFJObRX2TR04u6s', '27824048')


def test_commission_requires_completed_fully_paid_order_and_all_costs():
    items = [
        SimpleNamespace(quantity=2, unit_price=100, cost_price_snapshot=60),
        SimpleNamespace(quantity=1, unit_price=100, cost_price_snapshot=120),
    ]
    order = SimpleNamespace(
        status='Hoàn tất',
        paid_amount=270,
        total_amount=270,
        sales_user_id=1,
        commission_override=None,
        discount_amount=30,
        vat_amount=20,
        items=items,
    )

    result = order_commission_summary(order)
    assert result == {'status': 'calculated', 'commission': 60, 'missing_items': 0}
    breakdown = calculate_order_commission_breakdown(order)
    assert breakdown['commission'] == 60
    assert [line['commission'] for line in breakdown['lines']] == [60, 0]
    assert [line['allocated_discount'] for line in breakdown['lines']] == [20, 10]
    assert [line['net_revenue'] for line in breakdown['lines']] == [180, 90]

    order.status = 'Đang xử lý'
    assert order_commission_summary(order)['status'] == 'not_completed'
    order.status = 'Hoàn tất'
    order.paid_amount = 269
    assert order_commission_summary(order)['status'] == 'not_fully_paid'
    order.paid_amount = 270
    items[1].cost_price_snapshot = None
    assert order_commission_summary(order) == {
        'status': 'missing_cost',
        'commission': None,
        'missing_items': 1,
    }


def test_cost_image_matching_requires_unique_exact_identity_and_full_unit():
    order_items = [
        SimpleNamespace(
            id=1,
            product_code='HGM 251.241',
            product_name='Sơn đá hạt tự nhiên',
            unit='Thùng 25kg',
        ),
        SimpleNamespace(
            id=2,
            product_code='HGS 251.142',
            product_name='Sơn đá hạt',
            unit='thùng 25 kg',
        ),
        SimpleNamespace(
            id=3,
            product_code='primer',
            product_name='sơn lót gai theo màu HGM 251.241',
            unit='LÍT',
        ),
        SimpleNamespace(
            id=4,
            product_code='primer',
            product_name='sơn lót gai theo màu HGM 251.142',
            unit='lít',
        ),
        SimpleNamespace(
            id=5,
            product_code='',
            product_name='Keo phủ siêu bóng',
            unit='Lon 5kg',
        ),
    ]
    cost_rows = [
        {
            'product_code': 'HGM-251.241',
            'product_name': 'Sơn đá IHATA HGM 251.241',
            'unit': 'Thùng 25kg',
            'cost_price': 1029000,
        },
        {
            'product_code': 'HGS-251.142',
            'product_name': 'Sơn đá IHATA HGS 251.142',
            'unit': 'Thùng 25 kg',
            'cost_price': 1029000,
        },
        {
            'product_code': '',
            'product_name': 'Sơn lót Primer IHATA nhám theo màu HGM 251.241',
            'unit': 'kg',
            'cost_price': 66150,
        },
        {
            'product_code': '',
            'product_name': 'Sơn lót Primer IHATA nhám theo màu HGM 251.142',
            'unit': 'kg',
            'cost_price': 66150,
        },
        {
            'product_code': '',
            'product_name': 'Keo phủ siêu bóng',
            'unit': 'Lon 25kg',
            'cost_price': 120000,
        },
    ]

    matches = match_commission_cost_rows(order_items, cost_rows)

    assert matches[1] == cost_rows[0]
    assert matches[2] == cost_rows[1]
    assert matches[3] is None
    assert matches[4] is None
    assert matches[5] is None


def test_cost_image_matching_rejects_duplicate_and_ambiguous_rows():
    order_items = [
        SimpleNamespace(
            id=1,
            product_code='SKU-1',
            product_name='Sơn đá',
            unit='Lon 5kg',
        ),
        SimpleNamespace(
            id=2,
            product_code='SKU-1',
            product_name='Sơn đá khác',
            unit='Lon 5 kg',
        ),
    ]
    cost_rows = [{
        'product_code': 'SKU-1',
        'product_name': 'Sơn đá IHATA',
        'unit': 'Lon 5kg',
        'cost_price': 100000,
    }]

    matches = match_commission_cost_rows(order_items, cost_rows)

    assert matches == {1: None, 2: None}


def test_order_document_displays_calculated_commission():
    suffix = uuid.uuid4().hex[:12]
    with app.app_context():
        admin = User.query.filter_by(username='test_admin').first()
        assert admin
        customer = Customer(
            name=f'Commission order customer {suffix}',
            organization_id=admin.organization_id,
        )
        db.session.add(customer)
        db.session.flush()
        order = Order(
            organization_id=admin.organization_id,
            customer_id=customer.id,
            sales_user_id=admin.id,
            code=f'COMMISSION-ORDER-{suffix}',
            total_amount=300000,
            paid_amount=300000,
            status='Hoàn tất',
        )
        order.items.append(OrderItem(
            product_code='COMMISSION-TEST',
            product_name='Commission test product',
            unit='cái',
            quantity=1,
            unit_price=300000,
            cost_price_snapshot=200000,
        ))
        db.session.add(order)
        db.session.commit()
        customer_id, order_id = customer.id, order.id

    try:
        response = login_admin(app.test_client()).get(f'/orders/{order_id}')
        assert response.status_code == 200
        page = response.get_data(as_text=True)
        assert 'Tính hoa hồng' in page
        assert '100,000 đ' in page
        assert f'/orders/{order_id}/commission' in page
    finally:
        with app.app_context():
            order = db.session.get(Order, order_id)
            if order:
                db.session.delete(order)
            customer = db.session.get(Customer, customer_id)
            if customer:
                db.session.delete(customer)
            db.session.commit()


def test_cost_image_review_applies_confirmed_price_and_recalculates(monkeypatch):
    suffix = uuid.uuid4().hex[:12]
    with app.app_context():
        admin = User.query.filter_by(username='test_admin').first()
        assert admin
        customer = Customer(
            name=f'Cost image customer {suffix}',
            organization_id=admin.organization_id,
        )
        db.session.add(customer)
        db.session.flush()
        order = Order(
            organization_id=admin.organization_id,
            customer_id=customer.id,
            sales_user_id=admin.id,
            code=f'COST-IMAGE-{suffix}',
            total_amount=300000,
            paid_amount=300000,
            status='Hoàn tất',
        )
        order.items.append(OrderItem(
            product_code='HGM-251.241',
            product_name='Sơn đá IHATA HGM 251.241',
            unit='Lon 5kg',
            quantity=1,
            unit_price=300000,
        ))
        db.session.add(order)
        db.session.commit()
        customer_id, order_id = customer.id, order.id
        item_id = order.items[0].id

    ocr_result = {
        'rows': [{
            'product_code': '',
            'product_name': 'Sơn đá IHATA HGM 251.241',
            'unit': 'Lon 5kg',
            'quantity': 2,
            'unit_price': 246960,
            'line_total': 493920,
            'cost_price': 246960,
            'discount_allocated': 0,
        }],
        'discount_amount': 0,
        'vat_label': 'Thuế GTGT 8%',
    }
    monkeypatch.setattr(crm, 'read_commission_cost_image', lambda _image: ocr_result)
    client = login_admin(app.test_client())
    try:
        token = csrf_token(client, f'/orders/{order_id}')
        mismatched_unit_result = {
            **ocr_result,
            'rows': [{**ocr_result['rows'][0], 'unit': 'kg'}],
        }
        monkeypatch.setattr(
            crm,
            'read_commission_cost_image',
            lambda _image: mismatched_unit_result,
        )
        mismatch_review = client.post(
            f'/orders/{order_id}/commission-cost-image',
            data={
                '_csrf_token': token,
                'cost_image': (io.BytesIO(b'image bytes'), 'cost.png'),
            },
            content_type='multipart/form-data',
        )
        assert mismatch_review.status_code == 200
        mismatch_html = mismatch_review.get_data(as_text=True)
        assert 'name="review_token"' in mismatch_html
        assert f'name="cost_row_{item_id}"' in mismatch_html
        assert f'name="manual_cost_{item_id}"' in mismatch_html
        assert 'data-unit-match="false"' in mismatch_html
        assert 'Chọn một gợi ý để tự điền giá, hoặc nhập giá vốn theo ĐVT đơn.' in mismatch_html
        assert 'Xem trước giá vốn và hoa hồng' in mismatch_html
        with app.app_context():
            assert db.session.get(OrderItem, item_id).cost_price_snapshot is None

        monkeypatch.setattr(crm, 'read_commission_cost_image', lambda _image: ocr_result)
        review = client.post(
            f'/orders/{order_id}/commission-cost-image',
            data={
                '_csrf_token': token,
                'cost_image': (io.BytesIO(b'image bytes'), 'cost.png'),
            },
            content_type='multipart/form-data',
        )
        assert review.status_code == 200
        review_html = review.get_data(as_text=True)
        assert 'Giá vốn sau CK' in review_html
        assert '246,960 đ' in review_html
        assert f'name="cost_row_{item_id}"' in review_html
        assert f'name="manual_cost_{item_id}"' in review_html
        assert 'selected' in review_html
        assert 'data-unit-match="true"' in review_html
        assert 'Xem trước giá vốn và hoa hồng' in review_html
        assert 'Chi tiết hoa hồng tạm tính từng dòng' in review_html
        assert 'Doanh thu sau CK' in review_html
        assert '53,040 đ' in review_html
        assert 'Thuế GTGT 8%' in review_html
        selection_token = re.search(
            r'name="review_token" value="([^"]+)"',
            review_html,
        ).group(1)

        confirmation = client.post(
            f'/orders/{order_id}/commission-cost-image',
            data={
                '_csrf_token': token,
                'preview_costs': '1',
                'review_token': selection_token,
                f'cost_row_{item_id}': '0',
                f'manual_cost_{item_id}': '',
            },
        )
        assert confirmation.status_code == 200
        confirmation_html = confirmation.get_data(as_text=True)
        assert 'Giá vốn và hoa hồng dưới đây đã được tính theo lựa chọn của bạn' in confirmation_html
        assert '53,040 đ' in confirmation_html
        review_token = re.search(
            r'name="review_token" value="([^"]+)"',
            confirmation_html,
        ).group(1)

        invalid_token_response = client.post(
            f'/orders/{order_id}/commission-cost-image',
            data={
                '_csrf_token': token,
                'apply_costs': '1',
                'review_token': 'tampered-token',
            },
        )
        assert invalid_token_response.status_code == 302
        with app.app_context():
            assert db.session.get(OrderItem, item_id).cost_price_snapshot is None

        applied = client.post(
            f'/orders/{order_id}/commission-cost-image',
            data={
                '_csrf_token': token,
                'apply_costs': '1',
                'review_token': review_token,
            },
        )
        assert applied.status_code == 302
        with app.app_context():
            saved_order = db.session.get(Order, order_id)
            assert saved_order.items[0].cost_price_snapshot == 246960
            assert order_commission_summary(saved_order) == {
                'status': 'calculated',
                'commission': 53040,
                'missing_items': 0,
            }
            saved_order.status = 'Đã gửi sản xuất'
            saved_order.paid_amount = 0
            assert calculate_order_commission_amount(saved_order) == {
                'commission': 53040,
                'missing_items': 0,
            }
            db.session.commit()
        order_page = client.get(f'/orders/{order_id}').get_data(as_text=True)
        assert 'Tạm tính 53,040 đ' in order_page
    finally:
        with app.app_context():
            order = db.session.get(Order, order_id)
            if order:
                db.session.delete(order)
            customer = db.session.get(Customer, customer_id)
            if customer:
                db.session.delete(customer)
            db.session.commit()


def test_cost_image_review_uses_selected_suggestion_and_manual_fallback(monkeypatch):
    suffix = uuid.uuid4().hex[:12]
    with app.app_context():
        admin = User.query.filter_by(username='test_admin').first()
        customer = Customer(
            name=f'Manual cost customer {suffix}',
            organization_id=admin.organization_id,
        )
        db.session.add(customer)
        db.session.flush()
        order = Order(
            organization_id=admin.organization_id,
            customer_id=customer.id,
            sales_user_id=admin.id,
            code=f'MANUAL-COST-{suffix}',
            total_amount=300000,
            paid_amount=300000,
            status='Hoàn tất',
        )
        order.items.append(OrderItem(
            product_code='HGM-251.241',
            product_name='Sơn đá IHATA HGM 251.241',
            unit='Lon 5kg',
            quantity=1,
            unit_price=300000,
        ))
        db.session.add(order)
        db.session.commit()
        order_id, item_id = order.id, order.items[0].id
        customer_id = customer.id

    ocr_result = {
        'rows': [{
            'product_code': '',
            'product_name': 'Sơn đá IHATA HGM 251.241',
            'unit': 'kg',
            'quantity': 2,
            'unit_price': 20000,
            'line_total': 40000,
            'cost_price': 20000,
            'discount_allocated': 0,
        }],
        'discount_amount': 0,
        'vat_label': '',
    }
    monkeypatch.setattr(crm, 'read_commission_cost_image', lambda _image: ocr_result)
    client = login_admin(app.test_client())
    try:
        token = csrf_token(client, f'/orders/{order_id}')
        response = client.post(
            f'/orders/{order_id}/commission-cost-image',
            data={
                '_csrf_token': token,
                'cost_image': (io.BytesIO(b'image bytes'), 'cost.png'),
            },
            content_type='multipart/form-data',
        )
        html = response.get_data(as_text=True)
        selection_token = re.search(
            r'name="review_token" value="([^"]+)"',
            html,
        ).group(1)

        suggested_preview = client.post(
            f'/orders/{order_id}/commission-cost-image',
            data={
                '_csrf_token': token,
                'preview_costs': '1',
                'review_token': selection_token,
                f'cost_row_{item_id}': '0',
                f'manual_cost_{item_id}': '',
            },
        )
        suggested_html = suggested_preview.get_data(as_text=True)
        assert suggested_preview.status_code == 200
        assert '20,000 đ' in suggested_html
        assert 'ĐVT khác ĐVT đơn; giá đã chọn được áp dụng theo ĐVT đơn, không quy đổi.' in suggested_html
        apply_suggested_token = re.search(
            r'name="review_token" value="([^"]+)"',
            suggested_html,
        ).group(1)
        applied_suggestion = client.post(
            f'/orders/{order_id}/commission-cost-image',
            data={
                '_csrf_token': token,
                'apply_costs': '1',
                'review_token': apply_suggested_token,
            },
        )
        assert applied_suggestion.status_code == 302
        with app.app_context():
            assert db.session.get(OrderItem, item_id).cost_price_snapshot == 20000

        no_match_result = {
            **ocr_result,
            'rows': [{**ocr_result['rows'][0], 'product_name': 'Sản phẩm không có trong đơn'}],
        }
        monkeypatch.setattr(crm, 'read_commission_cost_image', lambda _image: no_match_result)
        second_upload = client.post(
            f'/orders/{order_id}/commission-cost-image',
            data={
                '_csrf_token': token,
                'cost_image': (io.BytesIO(b'image bytes'), 'cost.png'),
            },
            content_type='multipart/form-data',
        )
        second_html = second_upload.get_data(as_text=True)
        manual_selection_token = re.search(
            r'name="review_token" value="([^"]+)"',
            second_html,
        ).group(1)

        no_price_preview = client.post(
            f'/orders/{order_id}/commission-cost-image',
            data={
                '_csrf_token': token,
                'preview_costs': '1',
                'review_token': manual_selection_token,
                f'cost_row_{item_id}': '',
                f'manual_cost_{item_id}': '',
            },
        )
        assert 'Chọn một dòng từ ảnh hoặc nhập giá vốn theo ĐVT của đơn.' in (
            no_price_preview.get_data(as_text=True)
        )

        manual_preview = client.post(
            f'/orders/{order_id}/commission-cost-image',
            data={
                '_csrf_token': token,
                'preview_costs': '1',
                'review_token': manual_selection_token,
                f'cost_row_{item_id}': '',
                f'manual_cost_{item_id}': '123000',
            },
        )
        manual_html = manual_preview.get_data(as_text=True)
        assert manual_preview.status_code == 200
        assert 'Giá được nhập thủ công theo ĐVT đơn' in manual_html
        assert '123,000 đ' in manual_html
        apply_manual_token = re.search(
            r'name="review_token" value="([^"]+)"',
            manual_html,
        ).group(1)
        applied_manual = client.post(
            f'/orders/{order_id}/commission-cost-image',
            data={
                '_csrf_token': token,
                'apply_costs': '1',
                'review_token': apply_manual_token,
            },
        )
        assert applied_manual.status_code == 302
        with app.app_context():
            saved_item = db.session.get(OrderItem, item_id)
            assert saved_item.cost_price_snapshot == 123000
    finally:
        with app.app_context():
            order = db.session.get(Order, order_id)
            if order:
                db.session.delete(order)
            customer = db.session.get(Customer, customer_id)
            if customer:
                db.session.delete(customer)
            db.session.commit()


def test_sheet_sync_maps_employee_and_backfills_only_missing_snapshots(monkeypatch):
    suffix = uuid.uuid4().hex[:12]
    employee_code = f'employee-{suffix}'
    sales_username = f'sales_{suffix}'
    order_code = f'commission_{suffix}'
    client = login_admin(app.test_client())
    with app.app_context():
        admin = User.query.filter_by(username='test_admin').first()
        assert admin
        sales = User(
            username=sales_username,
            password_hash=generate_password_hash('SalesPass123!'),
            role='sales',
            organization_id=admin.organization_id,
        )
        db.session.add(sales)
        db.session.flush()
        customer = Customer(
            name=f'Commission customer {suffix}',
            assigned_user_id=sales.id,
            organization_id=admin.organization_id,
        )
        sheet_setting = Setting(
            organization_id=admin.organization_id,
            key='COMMISSION_GOOGLE_SHEET_URL',
            value='https://docs.google.com/spreadsheets/d/sheet-id/edit?gid=1',
        )
        db.session.add_all([sales, customer, sheet_setting])
        db.session.flush()
        order = Order(
            organization_id=admin.organization_id,
            customer_id=customer.id,
            sales_user_id=sales.id,
            code=order_code,
            total_amount=300000,
            paid_amount=300000,
            status='Hoàn tất',
        )
        order.items.append(OrderItem(
            product_code='I431',
            product_name='Sơn đá IHATA',
            unit='lon 5kg',
            quantity=1,
            unit_price=300000,
        ))
        db.session.add(order)
        db.session.commit()
        admin_org_id = admin.organization_id
        sales_id, customer_id, order_id, sheet_setting_id = (
            sales.id, customer.id, order.id, sheet_setting.id,
        )

    csv_text = (
        'Nhân viên,Mã sản phẩm,Tên sản phẩm,ĐVT,Giá vốn\n'
        f'{employee_code},I431,Sơn đá IHATA,lon 5kg,223.441\n'
        f'{employee_code},I431,Sơn đá IHATA,lon 25kg,931.000\n'
    )
    monkeypatch.setattr(crm, 'fetch_commission_sheet_csv', lambda *_: csv_text)
    token = csrf_token(client, '/settings')
    response = client.post(
        '/settings/commission-sheet/sync',
        data={'_csrf_token': token},
    )
    assert response.status_code == 302
    response = client.post(
        '/settings/commission-sheet/map',
        data={
            '_csrf_token': token,
            'employee_code': employee_code,
            'user_id': sales_id,
        },
    )
    assert response.status_code == 302
    response = client.post(
        f'/orders/create/{customer_id}',
        data={
            '_csrf_token': token,
            'product_code': 'I431',
            'product_name': 'Sơn đá IHATA',
            'unit': 'lon 5 kg',
            'quantity': '1',
            'unit_price': '300000',
            'discount_amount': '0',
            'vat_amount': '0',
            'paid_amount': '0',
            'status': 'Hoàn tất',
        },
    )
    assert response.status_code == 302
    created_order_id = int(response.headers['Location'].rstrip('/').rsplit('/', 1)[-1])
    with app.app_context():
        item = OrderItem.query.filter_by(order_id=order_id).one()
        order = db.session.get(Order, order_id)
        assert item.cost_price_snapshot == 223441
        assert order_commission_summary(order) == {
            'status': 'calculated',
            'commission': 76559,
            'missing_items': 0,
        }
        created_order = db.session.get(Order, created_order_id)
        assert created_order.sales_user_id == sales_id
        assert created_order.items[0].cost_price_snapshot == 223441
        assert order_commission_summary(created_order)['status'] == 'not_fully_paid'
        assert SalesCostMapping.query.filter_by(
            organization_id=admin_org_id,
            employee_code=employee_code,
            user_id=sales_id,
        ).count() == 1
        assert SalesProductCost.query.filter_by(
            organization_id=admin_org_id,
            employee_code=employee_code,
        ).count() == 2

    response = client.post(
        f'/orders/{created_order_id}/payment',
        data={'_csrf_token': token, 'paid_amount': '300000'},
    )
    assert response.status_code == 302
    with app.app_context():
        created_order = db.session.get(Order, created_order_id)
        assert order_commission_summary(created_order) == {
            'status': 'calculated',
            'commission': 76559,
            'missing_items': 0,
        }
        for order in Order.query.filter_by(customer_id=customer_id).all():
            db.session.delete(order)
        db.session.delete(db.session.get(Customer, customer_id))
        SalesProductCost.query.filter_by(
            organization_id=admin_org_id,
            employee_code=employee_code,
        ).delete()
        SalesCostMapping.query.filter_by(
            organization_id=admin_org_id,
            employee_code=employee_code,
        ).delete()
        db.session.delete(db.session.get(Setting, sheet_setting_id))
        db.session.delete(db.session.get(User, sales_id))
        db.session.commit()


def test_sales_report_is_scoped_to_order_sales_owner():
    suffix = uuid.uuid4().hex
    ensure_test_admin()
    with app.app_context():
        admin = User.query.filter_by(username='test_admin').first()
        user_a = User(
            username=f'sales_a_{suffix}',
            password_hash=generate_password_hash('SalesPass123!'),
            role='sales',
            organization_id=admin.organization_id,
        )
        user_b = User(
            username=f'sales_b_{suffix}',
            password_hash=generate_password_hash('SalesPass123!'),
            role='sales',
            organization_id=admin.organization_id,
        )
        customer_a = Customer(
            name=f'A {suffix}', assigned_user=user_a,
            organization_id=admin.organization_id,
        )
        customer_b = Customer(
            name=f'B {suffix}', assigned_user=user_b,
            organization_id=admin.organization_id,
        )
        db.session.add_all([user_a, user_b, customer_a, customer_b])
        db.session.flush()
        order_a = Order(
            organization_id=admin.organization_id,
            customer_id=customer_a.id,
            sales_user_id=user_a.id,
            code=f'ORDER_A_{suffix}',
            total_amount=100,
            status='Mới',
        )
        order_b = Order(
            organization_id=admin.organization_id,
            customer_id=customer_b.id,
            sales_user_id=user_b.id,
            code=f'ORDER_B_{suffix}',
            total_amount=100,
            status='Mới',
        )
        db.session.add_all([order_a, order_b])
        db.session.commit()
        user_a_id, user_b_id = user_a.id, user_b.id
        customer_a_id, customer_b_id = customer_a.id, customer_b.id
        order_a_id, order_b_id = order_a.id, order_b.id

    try:
        client = app.test_client()
        assert client.post(
            '/login',
            data={'username': f'sales_a_{suffix}', 'password': 'SalesPass123!'},
        ).status_code == 302
        response = client.get('/reports/commission')
        assert response.status_code == 200
        text = response.get_data(as_text=True)
        assert f'ORDER_A_{suffix}' in text
        assert f'ORDER_B_{suffix}' not in text
        assert client.get(f'/orders/{order_b_id}/commission').status_code == 404
        assert client.get(f'/orders/{order_a_id}/commission').status_code == 200
    finally:
        with app.app_context():
            db.session.delete(db.session.get(Order, order_a_id))
            db.session.delete(db.session.get(Order, order_b_id))
            db.session.delete(db.session.get(Customer, customer_a_id))
            db.session.delete(db.session.get(Customer, customer_b_id))
            db.session.delete(db.session.get(User, user_a_id))
            db.session.delete(db.session.get(User, user_b_id))
            db.session.commit()
