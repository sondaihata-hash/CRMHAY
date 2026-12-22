import os
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest.mock as mock
import uuid

from app import app, build_customer_from_message, extract_phone_numbers, extract_location, resolve_page_access_tokens, resolve_facebook_pages, get_setting_value, fetch_facebook_json, write_customer_snapshot
from auth_helpers import login_admin


def test_tests_use_an_isolated_temporary_database():
    import app as app_module

    db_uri = app.config['SQLALCHEMY_DATABASE_URI']
    test_database_path = os.environ['CRM_TEST_DATABASE_PATH']

    assert db_uri == f'sqlite:///{Path(test_database_path).as_posix()}'
    assert os.path.abspath(test_database_path) != os.path.abspath(app_module.DB_PATH)


def test_customer_column_migration_uses_postgres_timestamp(monkeypatch):
    import app as app_module

    statements = []

    class EmptyCustomerInspector:
        def get_columns(self, table_name):
            assert table_name == 'customer'
            return []

    with app.app_context():
        monkeypatch.setattr(
            app_module, 'inspect', lambda engine: EmptyCustomerInspector(),
        )
        monkeypatch.setattr(
            app_module.db.session,
            'execute',
            lambda statement: statements.append(str(statement)),
        )
        monkeypatch.setattr(app_module.db.session, 'commit', lambda: None)

        app_module.ensure_customer_columns()

    assert (
        'ALTER TABLE customer ADD COLUMN phone_source_at TIMESTAMP'
        in statements
    )


def test_scheduled_messenger_sync_runs_for_default_organization(monkeypatch):
    import app as app_module

    sync = mock.Mock(return_value=(4, [{'id': 'PAGE_1'}, {'id': 'PAGE_2'}]))
    monkeypatch.setattr(app_module, 'default_organization_id', lambda: 23)
    monkeypatch.setattr(app_module, 'get_facebook_token', lambda: 'test-token')
    monkeypatch.setattr(app_module, 'sync_facebook_inbox', sync)

    app_module.run_scheduled_facebook_inbox_sync()

    sync.assert_called_once()
    assert sync.call_args.args[0] == 23
    assert callable(sync.call_args.kwargs.get('progress_callback'))


def test_dashboard_route_exposes_crm_summary():
    from app import Customer, Order

    with app.app_context():
        db = __import__('app').db
        db.session.query(Order).filter(Order.code.like('DASHBOARD-TEST-%')).delete(synchronize_session=False)
        db.session.query(Customer).filter(Customer.name == 'Dashboard Test').delete(synchronize_session=False)
        db.session.commit()
        customer = Customer(name='Dashboard Test', phone='0987654321', source='manual')
        db.session.add(customer)
        db.session.flush()
        order = Order(customer_id=customer.id, code=f'DASHBOARD-TEST-{uuid.uuid4().hex}', total_amount=1250000, status='Mới')
        db.session.add(order)
        db.session.commit()

        response = login_admin(app.test_client()).get('/')

        assert response.status_code == 200
        assert 'Dashboard Test' in response.get_data(as_text=True)
        assert '1,250,000' in response.get_data(as_text=True)

        db.session.delete(order)
        db.session.delete(customer)
        db.session.commit()


def test_homepage_shows_marketing_and_docs_for_unauthed_users():
    response = app.test_client().get('/')
    body = response.get_data(as_text=True)

    assert response.status_code == 200
    assert 'CRM HAY' in body
    assert 'Hướng dẫn sử dụng' in body
    assert 'Sales' in body
    assert 'Admin' in body


def test_customer_snapshot_is_written_as_json():
    snapshot_path = Path(tempfile.gettempdir()) / 'crmhay-customer-snapshot-test.json'
    with app.app_context(), mock.patch('app.CUSTOMER_SNAPSHOT_PATH', str(snapshot_path)):
        write_customer_snapshot()
        payload = json.loads(snapshot_path.read_text(encoding='utf-8'))
        assert 'generated_at' in payload
        assert payload['customer_count'] == len(payload['customers'])
    snapshot_path.unlink(missing_ok=True)


def test_extract_phone_numbers_from_message():
    text = "Xin chào, tôi ở Hà Nội, gọi cho tôi qua số 0987654321 hoặc 024 9999 9999"
    numbers = extract_phone_numbers(text)
    assert "0987654321" in numbers
    assert "02499999999" in numbers or "024 9999 9999" in text


def test_extract_phone_numbers_normalizes_country_code_without_plus():
    assert extract_phone_numbers('Gọi 84987654321') == ['0987654321']


def test_extract_phone_numbers_normalizes_formatted_country_code():
    assert extract_phone_numbers('Gọi +84 987 654 321') == ['0987654321']


def test_extract_phone_numbers_normalizes_formatted_country_code_landline():
    assert extract_phone_numbers('Gọi +84 24 9999 9999') == ['02499999999']


def test_extract_customer_phone_numbers_ignores_page_messages_and_hotlines():
    from app import extract_customer_phone_numbers

    messages = [
        {'from': {'id': 'PAGE'}, 'message': 'Hotline 0909123456'},
        {'from': {'id': 'CUSTOMER'}, 'message': 'Số của tôi 0912345678'},
        {'from': {'id': 'PAGE'}, 'message': 'Gọi lại hotline 0911111111'},
        {'message': 'System phone 0988888888'},
    ]

    with mock.patch.dict('os.environ', {'CRM_HOTLINE_NUMBERS': '0912345678'}, clear=False):
        assert extract_customer_phone_numbers(messages, 'PAGE') == []

    with mock.patch.dict('os.environ', {'CRM_HOTLINE_NUMBERS': '0909123456,0911111111'}, clear=False):
        assert extract_customer_phone_numbers(messages, 'PAGE') == ['0912345678']


def test_extract_customer_phone_numbers_always_ignores_company_hotline():
    from app import extract_customer_phone_numbers

    messages = [
        {'from': {'id': 'CUSTOMER'}, 'message': 'Số của tôi 0707866676'},
    ]

    with mock.patch.dict('os.environ', {}, clear=True):
        assert extract_customer_phone_numbers(messages, 'PAGE') == []


def test_default_hotline_numbers_include_new_company_numbers():
    from app import DEFAULT_HOTLINE_NUMBERS

    assert '0794753133' in DEFAULT_HOTLINE_NUMBERS
    assert '0918374251' in DEFAULT_HOTLINE_NUMBERS
    assert '0918374257' in DEFAULT_HOTLINE_NUMBERS
    assert '0978587075' in DEFAULT_HOTLINE_NUMBERS


def test_facebook_rescan_clears_old_phone_when_no_customer_phone_is_found():
    from app import Customer, db, import_facebook_messages

    with app.app_context():
        customer = Customer(
            name='Rescan Customer', facebook_id='RESCAN_001', source='facebook',
            phone='0909123456', conversation_id='RESCAN_CONV',
        )
        db.session.add(customer)
        db.session.commit()

        import_facebook_messages([{
            'name': 'Rescan Customer', 'facebook_id': 'RESCAN_001',
            'conversation_id': 'RESCAN_CONV', 'message': 'Xin chào',
            'from_facebook_sync': True,
        }])

        assert customer.phone is None or customer.phone == ''
        db.session.delete(customer)
        db.session.commit()


def test_facebook_import_without_phone_preserves_existing_customer_phone():
    from app import Customer, db, import_facebook_messages

    with app.app_context():
        customer = Customer(
            name='Existing Phone Customer', facebook_id='EXISTING_PHONE_001',
            source='facebook', phone='0909123456', conversation_id='EXISTING_PHONE_CONV',
        )
        db.session.add(customer)
        db.session.commit()

        import_facebook_messages([{
            'name': 'Existing Phone Customer',
            'facebook_id': 'EXISTING_PHONE_001',
            'conversation_id': 'EXISTING_PHONE_CONV',
            'message': 'Xin chào',
        }])

        assert customer.phone == '0909123456'
        db.session.delete(customer)
        db.session.commit()


def test_facebook_import_does_not_create_customer_without_phone():
    from app import Customer, db, import_facebook_messages

    facebook_id = f'NO_PHONE_{uuid.uuid4().hex}'
    with app.app_context():
        imported, updated = import_facebook_messages([{
            'name': 'Facebook User Without Phone',
            'facebook_id': facebook_id,
            'message': 'Xin chào, tôi cần tư vấn.',
        }])

        assert (imported, updated) == (0, 0)
        assert Customer.query.filter_by(facebook_id=facebook_id).first() is None


def test_facebook_import_updates_existing_phone_match_without_creating_profile():
    from app import Customer, db, default_organization_id, import_facebook_messages

    suffix = uuid.uuid4().hex
    phone = '09' + str(uuid.uuid4().int % 100000000).zfill(8)
    customer_id = None
    with app.app_context():
        customer = Customer(
            organization_id=default_organization_id(),
            name=f'Existing CRM customer {suffix}',
            facebook_id=f'EXISTING_FB_{suffix}',
            conversation_id=f'EXISTING_CONV_{suffix}',
            phone=phone,
            source='manual',
            message_excerpt='Tin nhắn cũ',
            message_count=3,
        )
        db.session.add(customer)
        db.session.commit()
        customer_id = customer.id

    try:
        with app.app_context():
            imported, updated = import_facebook_messages([{
                'name': f'Facebook name from another Page {suffix}',
                'facebook_id': f'OTHER_PAGE_FB_{suffix}',
                'conversation_id': f'OTHER_PAGE_CONV_{suffix}',
                'page_id': f'OTHER_PAGE_{suffix}',
                'phone': f'+84 {phone[1:]}',
                'message': 'Khách nhắn từ Page khác',
                'message_count': 2,
            }])
            saved_customer = db.session.get(Customer, customer_id)

            assert (imported, updated) == (0, 1)
            assert Customer.query.filter_by(
                organization_id=saved_customer.organization_id,
                phone=phone,
            ).count() == 1
            assert saved_customer.name == f'Existing CRM customer {suffix}'
            assert saved_customer.facebook_id == f'EXISTING_FB_{suffix}'
            assert saved_customer.conversation_id == f'EXISTING_CONV_{suffix}'
            assert saved_customer.phone == phone
            assert saved_customer.source == 'manual'
            assert saved_customer.message_excerpt == 'Khách nhắn từ Page khác'
            assert saved_customer.message_count == 5
    finally:
        with app.app_context():
            customer = db.session.get(Customer, customer_id)
            if customer:
                db.session.delete(customer)
                db.session.commit()


def test_extract_location_from_message():
    text = "Mình ở quận 7, thành phố Hồ Chí Minh, cần tư vấn gói dịch vụ"
    location = extract_location(text)
    assert location == "Quận 7, Thành phố Hồ Chí Minh"


def test_extract_location_does_not_treat_generic_words_as_a_location():
    text = "Mình cần tư vấn gói dịch vụ, chưa biết chọn loại nào"

    assert extract_location(text) == ""


def test_extract_location_stops_before_phone_and_request_details():
    text = "Địa chỉ ở Đà Nẵng, số điện thoại 0911222333, cần báo giá"

    assert extract_location(text) == "Đà Nẵng"


def test_extract_location_stops_before_phone_without_comma():
    text = "Mình ở Hà Nội sđt 0987654321"

    assert extract_location(text) == "Hà Nội"


def test_extract_location_stops_before_long_conversational_message():
    text = "Mình ở Bắc Giang huyện Việt Yên mình là nhà thầu thợ và thi công sơn"

    assert extract_location(text) == "Bắc Giang Huyện Việt Yên"


def test_extract_location_ignores_non_location_phrases():
    assert extract_location("Mình ở nhà, cần tư vấn") == ""
    assert extract_location("Tôi ở đây, muốn mua hàng") == ""


def test_extract_location_normalizes_common_city_abbreviation():
    assert extract_location("Tôi ở TP.HCM, cần tư vấn") == "Hồ Chí Minh"


def test_new_hanoi_facebook_customers_rotate_by_day_and_override_page_owner():
    from app import (
        Customer,
        HanoiSalesDailyRotation,
        Setting,
        User,
        db,
        default_organization_id,
        get_hanoi_daily_sales_user_id,
        hanoi_local_date,
        import_facebook_messages,
        is_hanoi_location,
        update_customer_facebook_phone_source,
    )
    from datetime import timedelta
    from werkzeug.security import generate_password_hash

    suffix = uuid.uuid4().hex
    page_id = f'HANOI_PAGE_{suffix}'
    facebook_ids = [f'HANOI_FB_{suffix}_{index}' for index in (1, 2)]
    with app.app_context():
        organization_id = default_organization_id()
        sales_users = [
            User(
                username=f'hanoi_daily_{suffix}_{index}',
                full_name=f'Hanoi Daily Sales {index}',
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
        tomorrow = today + timedelta(days=1)
        setting = Setting(
            organization_id=organization_id,
            key='HANOI_SALES_DAILY_ROTATION',
            value=json.dumps({
                'user_ids': sales_ids[:2],
                'start_date': today.isoformat(),
            }),
        )
        db.session.add(setting)
        db.session.commit()

    messages = [{
        'name': f'Hanoi customer {index}',
        'facebook_id': facebook_ids[index - 1],
        'conversation_id': f'HANOI_CONV_{suffix}_{index}',
        'phone': f'09{uuid.uuid4().int % 100000000:08d}',
        'location': 'Ha Noi',
        'page_id': page_id,
        'page_name': 'Hanoi Test Page',
        'message': 'Tôi cần báo giá',
        'message_count': 1,
    } for index in (1, 2)]
    try:
        assert is_hanoi_location('Quận Cầu Giấy, Hà Nội')
        assert is_hanoi_location('Ha Noi')
        assert not is_hanoi_location('Hà Nam')

        with app.app_context():
            imported, updated = import_facebook_messages(
                messages,
                page_sales_assignments={page_id: sales_ids[2]},
            )
            customers = Customer.query.filter(
                Customer.organization_id == organization_id,
                Customer.facebook_id.in_(facebook_ids),
            ).order_by(Customer.facebook_id).all()

            assert (imported, updated) == (2, 0)
            assert len(customers) == 2
            assert {customer.assigned_user_id for customer in customers} == {
                sales_ids[0],
            }
            assert all(customer.auto_assigned_page_id is None for customer in customers)
            assert all(is_hanoi_location(customer.location) for customer in customers)
            assert get_hanoi_daily_sales_user_id(
                organization_id, today,
            ) == sales_ids[0]
            assert get_hanoi_daily_sales_user_id(
                organization_id, tomorrow,
            ) == sales_ids[1]

            update_customer_facebook_phone_source(
                customers[0],
                page_id,
                'Hanoi Test Page',
                customers[0].phone,
                datetime.utcnow() + timedelta(days=1),
                {page_id: sales_ids[2]},
            )
            assert customers[0].assigned_user_id == sales_ids[0]
            db.session.commit()
    finally:
        with app.app_context():
            for customer in Customer.query.filter(
                Customer.organization_id == organization_id,
                Customer.facebook_id.in_(facebook_ids),
            ).all():
                db.session.delete(customer)
            HanoiSalesDailyRotation.query.filter(
                HanoiSalesDailyRotation.organization_id == organization_id,
                HanoiSalesDailyRotation.rotation_date.in_([today, tomorrow]),
            ).delete(synchronize_session=False)
            Setting.query.filter_by(
                organization_id=organization_id,
                key='HANOI_SALES_DAILY_ROTATION',
            ).delete(synchronize_session=False)
            User.query.filter(User.id.in_(sales_ids)).delete(
                synchronize_session=False,
            )
            db.session.commit()


def test_extract_location_stops_at_request_after_attached_punctuation():
    assert extract_location("Mình ở Hà Nội,cần tư vấn") == "Hà Nội"
    assert extract_location("Mình ở Hà Nội.cần tư vấn") == "Hà Nội"


def test_build_customer_from_message_uses_facebook_fields():
    payload = {
        "name": "Lan Anh",
        "facebook_id": "123456789",
        "page_name": "Page Cửa Hàng",
        "message": "Mình sống ở Hà Nội, số 0987654321, muốn mua hàng",
        "message_date": "2026-08-13T10:00:00+0000",
    }

    customer = build_customer_from_message(payload)
    assert customer["name"] == "Lan Anh"
    assert customer["facebook_id"] == "123456789"
    assert customer["page_name"] == "Page Cửa Hàng"
    assert customer["phone"] == "0987654321"
    assert "hà nội" in customer["location"].lower()


def test_build_customer_from_message_rejects_hotline_phone():
    payload = {
        'name': 'Khách hàng',
        'phone': '0707866676',
        'message': 'Liên hệ giúp tôi',
    }

    assert build_customer_from_message(payload)['phone'] == ''


def test_hotline_cleanup_removes_existing_formatted_company_number():
    from app import Customer, clear_configured_hotlines_from_customers, db

    with app.app_context():
        customer = Customer(
            name='Stale Hotline Customer', phone='+84 707 866 676', source='facebook',
        )
        db.session.add(customer)
        db.session.commit()

        assert clear_configured_hotlines_from_customers() == 1
        assert customer.phone == ''

        db.session.delete(customer)
        db.session.commit()


def test_build_customer_from_message_rejects_formatted_hotline_phone():
    assert build_customer_from_message({
        'name': 'Khách hàng', 'phone': '+84 707 866 676',
    })['phone'] == ''


def test_resolve_page_access_tokens_falls_back_to_page_lookup_without_page_id():
    pages = [{"id": "101", "name": "Page One"}, {"id": "202", "name": "Page Two"}]

    def fake_fetch(endpoint, token, extra_params=None):
        if endpoint == "me/accounts":
            return {"data": pages}
        if endpoint == "101":
            return {"id": "101", "access_token": "page_token_101"}
        if endpoint == "202":
            return {"id": "202", "access_token": "page_token_202"}
        raise AssertionError(f"Unexpected endpoint: {endpoint}")

    resolved = resolve_page_access_tokens("system_user_token", pages, fake_fetch)

    assert resolved[0]["access_token"] == "page_token_101"
    assert resolved[1]["access_token"] == "page_token_202"


def test_facebook_token_can_be_loaded_from_database_settings():
    from app import db, Setting

    with app.app_context():
        Setting.query.filter_by(key='FACEBOOK_PAGE_ACCESS_TOKEN').delete()
        db.session.add(Setting(key='FACEBOOK_PAGE_ACCESS_TOKEN', value='db_token_123'))
        db.session.commit()

        assert get_setting_value('FACEBOOK_PAGE_ACCESS_TOKEN') == 'db_token_123'

        Setting.query.filter_by(key='FACEBOOK_PAGE_ACCESS_TOKEN').delete()
        db.session.commit()


def test_fetch_facebook_json_keeps_pagination_query_string_valid():
    import unittest.mock as mock

    captured = {}

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def read(self):
            return b'{"data": []}'

    def fake_urlopen(request, timeout=25):
        captured['url'] = request.full_url
        return FakeResponse()

    next_url = 'https://graph.facebook.com/v19.0/123/conversations?fields=participants{id,name}&limit=25&after=abc'
    with mock.patch('app.urlopen', side_effect=fake_urlopen):
        result = fetch_facebook_json(next_url, 'token_123', {'limit': '25'})

    assert result == {'data': []}
    assert captured['url'].count('?') == 1
    assert 'after=abc' in captured['url']
    assert 'access_token=token_123' in captured['url']


def test_fetch_facebook_json_retries_transient_server_errors_once():
    from urllib.error import HTTPError
    import unittest.mock as mock

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def read(self):
            return b'{"data": []}'

    transient_error = HTTPError(
        'https://graph.facebook.com/v19.0/123', 500, 'Internal Server Error', {}, None,
    )
    with mock.patch('app.urlopen', side_effect=[transient_error, FakeResponse()]) as urlopen, \
         mock.patch('app.time.sleep') as sleep:
        assert fetch_facebook_json('123', 'token_123') == {'data': []}

    assert urlopen.call_count == 2
    sleep.assert_called_once_with(1)


def test_customers_sort_route_supports_date_newest_and_page():
    from app import db, Customer

    with app.app_context():
        names = ["Sort Alpha", "Sort Beta", "Sort Gamma"]
        Customer.query.filter(Customer.name.in_(names)).delete()
        db.session.commit()

        now = datetime.utcnow()
        customers = [
            Customer(name="Sort Gamma", source="facebook", page_name="Page B", last_message_date=now - timedelta(days=3), created_at=now - timedelta(days=5)),
            Customer(name="Sort Beta", source="facebook", page_name="Page A", last_message_date=now - timedelta(days=1), created_at=now - timedelta(days=2)),
            Customer(name="Sort Alpha", source="facebook", page_name="Page C", last_message_date=now - timedelta(days=2), created_at=now - timedelta(days=4)),
        ]
        for customer in customers:
            db.session.add(customer)
        db.session.commit()

        client = login_admin(app.test_client())

        date_resp = client.get('/customers?sort=date')
        assert date_resp.status_code == 200
        date_html = date_resp.get_data(as_text=True)
        assert date_html.index('Sort Beta') < date_html.index('Sort Alpha') < date_html.index('Sort Gamma')

        newest_resp = client.get('/customers?sort=newest')
        assert newest_resp.status_code == 200
        newest_html = newest_resp.get_data(as_text=True)
        assert newest_html.index('Sort Beta') < newest_html.index('Sort Alpha') < newest_html.index('Sort Gamma')

        page_resp = client.get('/customers?sort=page')
        assert page_resp.status_code == 200
        page_html = page_resp.get_data(as_text=True)
        assert page_html.index('Sort Beta') < page_html.index('Sort Gamma') < page_html.index('Sort Alpha')

        Customer.query.filter(Customer.name.in_(names)).delete()
        db.session.commit()


def test_resolve_facebook_pages_accepts_page_access_token_without_me_accounts():
    calls = []

    def fake_fetch(endpoint, token, extra_params=None):
        calls.append((endpoint, token, extra_params))
        if endpoint == "me":
            return {"id": "page_999", "name": "Page Demo"}
        raise AssertionError(f"Unexpected endpoint: {endpoint}")

    resolved = resolve_facebook_pages("page_token_only", fake_fetch)

    assert resolved == [{"id": "page_999", "name": "Page Demo", "access_token": "page_token_only"}]
    assert calls[0][0] == "me"


def test_sync_zalo_customer_message_handles_local_personal_chat():
    from app import Customer, MessageLog, db, sync_zalo_customer_message

    with app.app_context():
        customer = Customer(name='Zalo Personal Test', phone='0909000001', source='manual')
        db.session.add(customer)
        db.session.commit()

        payload = {
            'sender_id': 'zalo-user-777',
            'customer_phone': '0909000001',
            'message': 'Mình muốn hỏi thêm về sản phẩm.',
            'sent_at': '2026-08-31T09:00:00Z',
        }

        synced = sync_zalo_customer_message(payload)
        assert synced is not None
        assert synced.id == customer.id
        assert MessageLog.query.filter_by(customer_id=customer.id, sender_type='customer').count() >= 1

        db.session.delete(customer)
        db.session.commit()


def test_fetch_managed_excludes_page_id_from_customer():
    """When latest message sender is the page, customer should come from participants."""
    import unittest.mock as mock
    from app import fetch_managed_facebook_messages

    page_id = "PAGE_111"
    conversations_response = {
        "data": [
            {
                "participants": {"data": [
                    {"id": page_id, "name": "My Page"},
                    {"id": "CUST_A", "name": "Alice"},
                ]},
                "messages": {"data": [
                    {"from": {"id": page_id, "name": "My Page"}, "message": "Cảm ơn bạn", "created_time": "2026-08-01T10:00:00+0000"},
                    {"from": {"id": "CUST_A", "name": "Alice"}, "message": "Số tôi 0912345678", "created_time": "2026-07-31T10:00:00+0000"},
                ]},
            },
            {
                "participants": {"data": [
                    {"id": page_id, "name": "My Page"},
                    {"id": "CUST_B", "name": "Bob"},
                ]},
                "messages": {"data": [
                    {"from": {"id": page_id, "name": "My Page"}, "message": "Chào bạn", "created_time": "2026-08-02T10:00:00+0000"},
                    {"from": {"id": "CUST_B", "name": "Bob"}, "message": "SĐT 0988777666", "created_time": "2026-08-01T10:00:00+0000"},
                ]},
            },
        ],
        "paging": {},
    }

    def fake_fetch(endpoint, token, extra_params=None):
        if endpoint == "me/accounts":
            return {"data": [{"id": page_id, "name": "My Page", "access_token": "tok"}]}
        if endpoint == f"{page_id}/conversations":
            return {"data": [conversations_response["data"][0]], "paging": {"next": "customer-next"}}
        if endpoint == "customer-next":
            return {"data": [conversations_response["data"][1]], "paging": {}}
        if endpoint == page_id:
            return {"id": page_id, "name": "My Page", "access_token": "tok"}
        return {}

    with mock.patch("app.fetch_facebook_json", side_effect=fake_fetch), \
         mock.patch.dict("os.environ", {"FACEBOOK_PAGE_ACCESS_TOKEN": "tok"}):
        results = fetch_managed_facebook_messages(max_pages=1, max_conversations_per_page=10)

    assert len(results) == 2
    ids = {r["facebook_id"] for r in results}
    # Both customers should have distinct IDs, neither should be the page ID
    assert page_id not in ids
    assert "CUST_A" in ids
    assert "CUST_B" in ids


def test_import_does_not_merge_different_fb_users_with_same_name():
    """Two FB users with same name but different facebook_id → 2 records."""
    import unittest.mock as mock
    from app import db, Customer, import_facebook_messages

    messages = [
        {"name": "Nguyễn Văn A", "facebook_id": "FB_001", "phone": "0911111111", "message": "Xin chào", "message_date": "2026-08-01T10:00:00+0000", "page_name": "Shop"},
        {"name": "Nguyễn Văn A", "facebook_id": "FB_002", "phone": "0922222222", "message": "Tôi cần mua", "message_date": "2026-08-02T10:00:00+0000", "page_name": "Shop"},
    ]

    with app.app_context():
        # Clean slate
        Customer.query.filter(Customer.facebook_id.in_(["FB_001", "FB_002"])).delete()
        Customer.query.filter(Customer.name == "Nguyễn Văn A", Customer.source == "facebook").delete()
        db.session.commit()

        imported, updated = import_facebook_messages(messages)

        customers = Customer.query.filter(Customer.facebook_id.in_(["FB_001", "FB_002"])).all()
        assert len(customers) == 2, f"Expected 2 distinct customers, got {len(customers)}"
        assert imported == 2
        assert updated == 0

        # Cleanup
        for c in customers:
            db.session.delete(c)
        db.session.commit()


def test_extract_latest_customer_phone_returns_page_and_message_time():
    from app import extract_latest_customer_phone

    phone, message_at = extract_latest_customer_phone([
        {
            'from': {'id': 'PAGE_PHONE_TEST'},
            'message': 'Page hotline 0901111222',
            'created_time': '2026-08-03T12:00:00+0000',
        },
        {
            'from': {'id': 'CUSTOMER_PHONE_TEST'},
            'message': 'Liên hệ 0901111222',
            'created_time': '2026-08-03T10:00:00+0000',
        },
        {
            'from': {'id': 'CUSTOMER_PHONE_TEST'},
            'message': 'Số mới 0987654321',
            'created_time': '2026-08-03T11:00:00+0000',
        },
    ], 'PAGE_PHONE_TEST')

    assert phone == '0987654321'
    assert message_at == datetime(2026, 8, 3, 11, 0)


def test_conversations_with_image_only_not_skipped():
    """Conversations where latest message is image-only but earlier message has phone → imported."""
    import unittest.mock as mock
    from app import fetch_managed_facebook_messages

    page_id = "PAGE_222"
    conversations_response = {
        "data": [
            {
                "participants": {"data": [
                    {"id": page_id, "name": "My Page"},
                    {"id": "CUST_IMG", "name": "Hình Ảnh User"},
                ]},
                "messages": {"data": [
                    {"from": {"id": "CUST_IMG", "name": "Hình Ảnh User"}, "message": "", "created_time": "2026-08-01T10:00:00+0000"},
                    {"from": {"id": "CUST_IMG", "name": "Hình Ảnh User"}, "message": "SĐT tôi 0966111222", "created_time": "2026-07-31T10:00:00+0000"},
                ]},
            },
        ],
        "paging": {},
    }

    def fake_fetch(endpoint, token, extra_params=None):
        if endpoint == "me/accounts":
            return {"data": [{"id": page_id, "name": "My Page", "access_token": "tok"}]}
        if endpoint == f"{page_id}/conversations":
            return conversations_response
        if endpoint == page_id:
            return {"id": page_id, "name": "My Page", "access_token": "tok"}
        return {}

    with mock.patch("app.fetch_facebook_json", side_effect=fake_fetch), \
         mock.patch.dict("os.environ", {"FACEBOOK_PAGE_ACCESS_TOKEN": "tok"}):
        results = fetch_managed_facebook_messages(max_pages=1, max_conversations_per_page=10)

    assert len(results) == 1
    assert results[0]["facebook_id"] == "CUST_IMG"
    assert results[0]["phone"] == "0966111222"


def test_build_customer_splits_name_and_maps_new_fields():
    """build_customer_from_message maps profile_pic, gender, locale, conversation_id, message_count."""
    from app import build_customer_from_message

    payload = {
        "name": "Nguyễn Văn Bình",
        "facebook_id": "999",
        "message": "Hello",
        "message_date": "2026-08-14T10:00:00+0000",
        "page_name": "Shop",
        "profile_pic": "https://example.com/pic.jpg",
        "gender": "male",
        "locale": "vi_VN",
        "conversation_id": "conv_123",
        "message_count": 5,
    }

    result = build_customer_from_message(payload)
    assert result["first_name"] == "Bình"
    assert result["last_name"] == "Nguyễn Văn"
    assert result["profile_pic"] == "https://example.com/pic.jpg"
    assert result["gender"] == "male"
    assert result["locale"] == "vi_VN"
    assert result["conversation_id"] == "conv_123"
    assert result["message_count"] == 5


def test_import_dedup_by_conversation_id():
    """Same conversation_id → update, not duplicate."""
    from app import db, Customer, import_facebook_messages

    messages = [
        {"name": "User A", "facebook_id": "U1", "phone": "0911111111", "conversation_id": "CONV_X", "message": "Hi", "message_date": "2026-08-14T10:00:00+0000", "page_name": "Shop"},
        {"name": "User A Updated", "facebook_id": "U1", "phone": "0911111111", "conversation_id": "CONV_X", "message": "Bye", "message_date": "2026-08-14T11:00:00+0000", "page_name": "Shop"},
    ]

    with app.app_context():
        Customer.query.filter(Customer.conversation_id == "CONV_X").delete()
        db.session.commit()

        imported, updated = import_facebook_messages(messages)
        assert imported == 1
        assert updated == 1

        customers = Customer.query.filter(Customer.conversation_id == "CONV_X").all()
        assert len(customers) == 1
        assert customers[0].name == "User A Updated"

        db.session.delete(customers[0])
        db.session.commit()


def test_fetch_managed_facebook_messages_uses_high_default_limit():
    """Default sync is sized for a real inbox, not only the first 100 chats."""
    import unittest.mock as mock
    from app import fetch_managed_facebook_messages

    page_id = "PAGE_SAFE"
    conversations = []
    for index in range(60):
        conversations.append({
            "id": f"CONV_{index}",
            "participants": {"data": [
                {"id": page_id, "name": "My Page"},
                {"id": f"CUST_{index}", "name": f"Customer {index}"},
            ]},
            "messages": {"data": [
                {"from": {"id": f"CUST_{index}", "name": f"Customer {index}"}, "message": f"Hello {index}", "created_time": "2026-08-01T10:00:00+0000"},
                {"from": {"id": f"CUST_{index}", "name": f"Customer {index}"}, "message": f"Gọi tôi 09{70000000 + index}", "created_time": "2026-07-31T10:00:00+0000"},
            ]},
        })

    def fake_fetch(endpoint, token, extra_params=None):
        if endpoint == "me/accounts":
            return {"data": [{"id": page_id, "name": "My Page", "access_token": "tok"}]}
        if endpoint == f"{page_id}/conversations":
            return {"data": [conversations[0]], "paging": {"next": "safe-next-1"}}
        if endpoint.startswith("safe-next-"):
            index = int(endpoint.rsplit("-", 1)[1])
            return {"data": [conversations[index]], "paging": {"next": f"safe-next-{index + 1}"} if index < 59 else {}}
        return {}

    with mock.patch("app.fetch_facebook_json", side_effect=fake_fetch), \
         mock.patch.dict("os.environ", {"FACEBOOK_PAGE_ACCESS_TOKEN": "tok"}, clear=False):
        results = fetch_managed_facebook_messages()

    assert len(results) == 60


def test_sync_default_limit_allows_thousands_of_conversations():
    from app import get_facebook_sync_limits

    assert get_facebook_sync_limits() == (None, 5000)


def test_fetch_managed_facebook_messages_scans_multiple_pages_and_filters_phone_and_location():
    import unittest.mock as mock
    from app import fetch_managed_facebook_messages

    page_one = "PAGE_ONE"
    page_two = "PAGE_TWO"

    def page_conversations(page_id, customer_name, customer_id, phone, location):
        return {
            "data": [{
                "id": f"CONV_{page_id}",
                "participants": {"data": [
                    {"id": page_id, "name": "My Page"},
                    {"id": customer_id, "name": customer_name},
                ]},
                "messages": {"data": [
                    {"from": {"id": customer_id, "name": customer_name}, "message": f"Xin chào, tôi ở {location}, sđt {phone}", "created_time": "2026-08-01T10:00:00+0000"},
                ]},
            }],
            "paging": {},
        }

    def fake_fetch(endpoint, token, extra_params=None):
        if endpoint == "me/accounts":
            return {"data": [
                {"id": page_one, "name": "Page One", "access_token": "tok_one"},
                {"id": page_two, "name": "Page Two", "access_token": "tok_two"},
            ]}
        if endpoint == f"{page_one}/conversations":
            return page_conversations(page_one, "Khách A", "CUST_A", "0987654321", "Hà Nội")
        if endpoint == f"{page_two}/conversations":
            return page_conversations(page_two, "Khách B", "CUST_B", "0911222333", "Đà Nẵng")
        return {}

    with mock.patch("app.fetch_facebook_json", side_effect=fake_fetch), \
         mock.patch.dict("os.environ", {"FACEBOOK_PAGE_ACCESS_TOKEN": "tok"}, clear=False):
        results = fetch_managed_facebook_messages(max_pages=5, max_conversations_per_page=10)

    assert len(results) == 2
    assert {r["facebook_id"] for r in results} == {"CUST_A", "CUST_B"}
    assert any(r["phone"] == "0987654321" and "hà nội" in (r["location"] or '').lower() for r in results)
    assert any(r["phone"] == "0911222333" and "đà nẵng" in (r["location"] or '').lower() for r in results)


def test_fetch_managed_facebook_messages_follows_conversation_paging():
    import unittest.mock as mock
    from app import fetch_managed_facebook_messages

    page_id = 'PAGE_PAGING'

    def conversation(index):
        customer_id = f'CUST_PAGE_{index}'
        return {
            'id': f'CONV_PAGE_{index}',
            'participants': {'data': [
                {'id': page_id, 'name': 'My Page'},
                {'id': customer_id, 'name': f'Customer {index}'},
            ]},
            'messages': {'data': [{
                'from': {'id': customer_id, 'name': f'Customer {index}'},
                'message': f'Số 09{700000000 + index}',
                'created_time': '2026-08-01T10:00:00+0000',
            }]},
        }

    def fake_fetch(endpoint, token, extra_params=None):
        if endpoint == 'me/accounts':
            return {'data': [{'id': page_id, 'name': 'My Page', 'access_token': 'tok'}]}
        if endpoint == f'{page_id}/conversations':
            return {'data': [conversation(0)], 'paging': {'next': 'paging-next-url'}}
        if endpoint == 'paging-next-url':
            return {'data': [conversation(25)], 'paging': {}}
        return {}

    with mock.patch('app.fetch_facebook_json', side_effect=fake_fetch), \
         mock.patch.dict('os.environ', {'FACEBOOK_PAGE_ACCESS_TOKEN': 'tok'}, clear=False):
        results = fetch_managed_facebook_messages(max_pages=1, max_conversations_per_page=100)

    assert len(results) == 2
    assert results[-1]['facebook_id'] == 'CUST_PAGE_25'


def test_facebook_sync_stops_at_saved_message_cursor_and_advances_checkpoint():
    import unittest.mock as mock
    from app import (
        FacebookSyncCursor, db, default_organization_id,
        fetch_managed_facebook_messages, save_facebook_sync_cursors,
    )

    page_id = f'PAGE_CURSOR_{uuid.uuid4().hex}'
    conversation_id = f'CONV_CURSOR_{uuid.uuid4().hex}'
    organization_id = None
    with app.app_context():
        organization_id = default_organization_id()
        db.session.add(FacebookSyncCursor(
            organization_id=organization_id,
            page_id=page_id,
            conversation_id=conversation_id,
            last_message_id='MESSAGE_2',
            last_message_at=datetime(2026, 8, 2, 10, 0, 0),
        ))
        db.session.commit()

    conversation = {
        'id': conversation_id,
        'participants': {'data': [
            {'id': page_id, 'name': 'My Page'},
            {'id': 'CUSTOMER_CURSOR', 'name': 'Customer Cursor'},
        ]},
        'messages': {'data': [
            {
                'id': 'MESSAGE_3',
                'from': {'id': 'CUSTOMER_CURSOR', 'name': 'Customer Cursor'},
                'message': 'Số điện thoại 0912345678, tin mới',
                'created_time': '2026-08-03T10:00:00+0000',
            },
            {
                'id': 'MESSAGE_2',
                'from': {'id': 'CUSTOMER_CURSOR', 'name': 'Customer Cursor'},
                'message': 'Tin đã lưu',
                'created_time': '2026-08-02T10:00:00+0000',
            },
            {
                'id': 'MESSAGE_1',
                'from': {'id': 'CUSTOMER_CURSOR', 'name': 'Customer Cursor'},
                'message': 'Tin cũ hơn',
                'created_time': '2026-08-01T10:00:00+0000',
            },
        ], 'paging': {'next': 'older-message-page'}},
    }
    calls = []

    def fake_fetch(endpoint, token, extra_params=None):
        calls.append((endpoint, extra_params))
        if endpoint == f'{page_id}/conversations':
            return {'data': [conversation], 'paging': {}}
        raise AssertionError(f'Unexpected Facebook API request: {endpoint}')

    updates = []
    progress_updates = []
    try:
        with mock.patch('app.fetch_all_facebook_pages', return_value=[{
            'id': page_id, 'name': 'Cursor Page', 'access_token': 'tok',
        }]), \
             mock.patch('app.resolve_page_access_tokens', side_effect=lambda token, pages: pages), \
             mock.patch('app.fetch_facebook_json', side_effect=fake_fetch), \
             mock.patch.dict('os.environ', {'FACEBOOK_PAGE_ACCESS_TOKEN': 'tok'}, clear=False):
            results = fetch_managed_facebook_messages(
                max_pages=1,
                max_conversations_per_page=10,
                checkpoint_updates=updates,
                organization_id=organization_id,
                progress_callback=lambda *values: progress_updates.append(values),
            )

        assert len(results) == 1
        assert results[0]['message_count'] == 1
        assert results[0]['message'] == 'Số điện thoại 0912345678, tin mới'
        assert len(calls) == 1
        assert 'messages.limit(100){id,' in calls[0][1]['fields']
        assert updates[0]['last_message_id'] == 'MESSAGE_3'
        assert progress_updates[-1][:3] == (1, 1, 1)

        with app.app_context():
            save_facebook_sync_cursors(updates, organization_id)
            cursor = FacebookSyncCursor.query.filter_by(
                organization_id=organization_id,
                page_id=page_id,
                conversation_id=conversation_id,
            ).one()
            assert cursor.last_message_id == 'MESSAGE_3'
            db.session.delete(cursor)
            db.session.commit()
    finally:
        with app.app_context():
            FacebookSyncCursor.query.filter_by(
                organization_id=organization_id,
                page_id=page_id,
                conversation_id=conversation_id,
            ).delete()
            db.session.commit()


def test_facebook_sync_saves_last_conversation_after_initial_scan():
    import unittest.mock as mock
    from app import (
        db, default_organization_id, fetch_managed_facebook_messages,
        save_facebook_page_sync_states, FacebookPageSyncState,
    )

    page_id = f'PAGE_BOUNDARY_{uuid.uuid4().hex}'
    first_conversation_id = f'CONV_FIRST_{uuid.uuid4().hex}'
    last_conversation_id = f'CONV_LAST_{uuid.uuid4().hex}'
    with app.app_context():
        organization_id = default_organization_id()

    def conversation(conversation_id):
        return {
            'id': conversation_id,
            'participants': {'data': [{'id': page_id, 'name': 'My Page'}]},
            'messages': {'data': []},
        }

    calls = []

    def fake_fetch(endpoint, token, extra_params=None):
        calls.append(endpoint)
        if endpoint == f'{page_id}/conversations':
            return {
                'data': [conversation(first_conversation_id)],
                'paging': {'next': 'initial-boundary-next-page'},
            }
        if endpoint == 'initial-boundary-next-page':
            return {'data': [conversation(last_conversation_id)], 'paging': {}}
        raise AssertionError(f'Unexpected Facebook API request: {endpoint}')

    page_updates = []
    with mock.patch('app.fetch_all_facebook_pages', return_value=[{
        'id': page_id, 'name': 'Boundary Page', 'access_token': 'tok',
    }]), \
         mock.patch('app.resolve_page_access_tokens', side_effect=lambda token, pages: pages), \
         mock.patch('app.fetch_facebook_json', side_effect=fake_fetch), \
         mock.patch('app.API_RATE_DELAY', 0), \
         mock.patch.dict('os.environ', {'FACEBOOK_PAGE_ACCESS_TOKEN': 'tok'}, clear=False):
        results = fetch_managed_facebook_messages(
            max_pages=1,
            max_conversations_per_page=10,
            organization_id=organization_id,
            page_checkpoint_updates=page_updates,
        )

    assert results == []
    assert calls == [f'{page_id}/conversations', 'initial-boundary-next-page']
    assert page_updates == [{
        'page_id': page_id,
        'latest_conversation_id': first_conversation_id,
    }]

    try:
        with app.app_context():
            save_facebook_page_sync_states(page_updates, organization_id)
            state = FacebookPageSyncState.query.filter_by(
                organization_id=organization_id,
                page_id=page_id,
            ).one()
            assert state.latest_conversation_id == first_conversation_id
    finally:
        with app.app_context():
            FacebookPageSyncState.query.filter_by(
                organization_id=organization_id,
                page_id=page_id,
            ).delete()
            db.session.commit()


def test_facebook_sync_scans_only_through_saved_conversation_boundary():
    import unittest.mock as mock
    from app import (
        db, default_organization_id, fetch_managed_facebook_messages,
        FacebookPageSyncState, FacebookSyncCursor,
    )

    page_id = f'PAGE_INCREMENTAL_{uuid.uuid4().hex}'
    boundary_id = f'CONV_BOUNDARY_{uuid.uuid4().hex}'
    older_id = f'CONV_OLDER_{uuid.uuid4().hex}'
    new_conversation_id = f'CONV_NEW_{uuid.uuid4().hex}'
    with app.app_context():
        organization_id = default_organization_id()
        db.session.add(FacebookPageSyncState(
            organization_id=organization_id,
            page_id=page_id,
            latest_conversation_id=boundary_id,
        ))
        db.session.add(FacebookSyncCursor(
            organization_id=organization_id,
            page_id=page_id,
            conversation_id=boundary_id,
            last_message_id='MESSAGE_BOUNDARY_OLD',
            last_message_at=datetime(2026, 8, 2, 10, 0, 0),
        ))
        db.session.commit()

    def conversation(conversation_id, customer_id, messages):
        return {
            'id': conversation_id,
            'participants': {'data': [
                {'id': page_id, 'name': 'My Page'},
                {'id': customer_id, 'name': customer_id},
            ]},
            'messages': {'data': messages},
        }

    new_conversation = conversation(new_conversation_id, 'CUSTOMER_NEW', [{
        'id': 'MESSAGE_NEW',
        'from': {'id': 'CUSTOMER_NEW', 'name': 'Customer New'},
        'message': 'Tin mới',
        'created_time': '2026-08-03T10:00:00+0000',
    }])
    boundary_conversation = conversation(boundary_id, 'CUSTOMER_BOUNDARY', [
        {
            'id': 'MESSAGE_BOUNDARY_NEW',
            'from': {'id': 'CUSTOMER_BOUNDARY', 'name': 'Customer Boundary'},
            'message': 'Tin mới ở hội thoại mốc',
            'created_time': '2026-08-03T09:00:00+0000',
        },
        {
            'id': 'MESSAGE_BOUNDARY_OLD',
            'from': {'id': 'CUSTOMER_BOUNDARY', 'name': 'Customer Boundary'},
            'message': 'Tin đã lưu',
            'created_time': '2026-08-02T10:00:00+0000',
        },
    ])
    older_conversation = conversation(older_id, 'CUSTOMER_OLDER', [{
        'id': 'MESSAGE_OLDER',
        'from': {'id': 'CUSTOMER_OLDER', 'name': 'Customer Older'},
        'message': 'Tin cũ hơn mốc',
        'created_time': '2026-08-01T10:00:00+0000',
    }])
    calls = []

    def fake_fetch(endpoint, token, extra_params=None):
        calls.append(endpoint)
        if endpoint == f'{page_id}/conversations':
            return {
                'data': [new_conversation, boundary_conversation, older_conversation],
                'paging': {'next': 'must-not-fetch-older-conversations'},
            }
        raise AssertionError(f'Unexpected Facebook API request: {endpoint}')

    try:
        page_updates = []
        with mock.patch('app.fetch_all_facebook_pages', return_value=[{
            'id': page_id, 'name': 'Incremental Page', 'access_token': 'tok',
        }]), \
             mock.patch('app.resolve_page_access_tokens', side_effect=lambda token, pages: pages), \
             mock.patch('app.fetch_facebook_json', side_effect=fake_fetch), \
             mock.patch('app.API_RATE_DELAY', 0), \
             mock.patch.dict('os.environ', {'FACEBOOK_PAGE_ACCESS_TOKEN': 'tok'}, clear=False):
            results = fetch_managed_facebook_messages(
                max_pages=1,
                max_conversations_per_page=10,
                organization_id=organization_id,
                page_checkpoint_updates=page_updates,
            )

        assert {item['facebook_id'] for item in results} == {
            'CUSTOMER_NEW', 'CUSTOMER_BOUNDARY',
        }
        assert calls == [f'{page_id}/conversations']
        assert page_updates == [{
            'page_id': page_id,
            'latest_conversation_id': new_conversation_id,
        }]

        with app.app_context():
            from app import save_facebook_page_sync_states
            save_facebook_page_sync_states(page_updates, organization_id)
            state = FacebookPageSyncState.query.filter_by(
                organization_id=organization_id,
                page_id=page_id,
            ).one()
            assert state.latest_conversation_id == new_conversation_id
    finally:
        with app.app_context():
            FacebookPageSyncState.query.filter_by(
                organization_id=organization_id,
                page_id=page_id,
            ).delete()
            FacebookSyncCursor.query.filter_by(
                organization_id=organization_id,
                page_id=page_id,
            ).delete()
            db.session.commit()


def test_facebook_page_sync_state_migrates_legacy_conversation_column():
    from sqlalchemy import create_engine, inspect, text
    from app import ensure_facebook_page_sync_state_columns

    engine = create_engine('sqlite:///:memory:')
    try:
        with engine.begin() as connection:
            connection.execute(text(
                'CREATE TABLE facebook_page_sync_state ('
                'id INTEGER PRIMARY KEY, last_conversation_id VARCHAR(200))'
            ))
            connection.execute(text(
                "INSERT INTO facebook_page_sync_state "
                "(id, last_conversation_id) VALUES (1, 'CONV_PREVIOUS')"
            ))

        ensure_facebook_page_sync_state_columns(engine)

        columns = {
            column['name']
            for column in inspect(engine).get_columns('facebook_page_sync_state')
        }
        with engine.connect() as connection:
            saved_conversation_id = connection.execute(text(
                'SELECT latest_conversation_id FROM facebook_page_sync_state WHERE id = 1'
            )).scalar_one()

        assert 'latest_conversation_id' in columns
        assert 'last_conversation_id' not in columns
        assert saved_conversation_id == 'CONV_PREVIOUS'
    finally:
        engine.dispose()


def test_facebook_sync_failure_truncates_progress_message():
    import unittest.mock as mock
    from app import SyncJob, _run_facebook_sync, db, default_organization_id

    job_id = str(uuid.uuid4())
    with app.app_context():
        db.session.add(SyncJob(
            id=job_id,
            organization_id=default_organization_id(),
            status='queued',
            message='Queued for test',
        ))
        db.session.commit()

    try:
        with mock.patch(
            'app.fetch_managed_facebook_messages',
            side_effect=ValueError('Facebook failure detail ' * 30),
        ):
            _run_facebook_sync(job_id)

        with app.app_context():
            job = SyncJob.query.filter_by(id=job_id).one()
            assert job.status == 'error'
            assert job.message.startswith('Đồng bộ thất bại:')
            assert len(job.progress_message) <= 300
    finally:
        with app.app_context():
            SyncJob.query.filter_by(id=job_id).delete()
            db.session.commit()


def test_facebook_sync_recovery_replaces_stale_progress_message():
    import unittest.mock as mock
    from app import (
        SyncJob, db, default_organization_id,
        recover_interrupted_facebook_syncs,
    )

    job_id = str(uuid.uuid4())
    with app.app_context():
        db.session.add(SyncJob(
            id=job_id,
            organization_id=default_organization_id(),
            status='running',
            message='Page 4/7: old progress',
            progress_message='Page 4/7: old progress',
        ))
        db.session.commit()

    try:
        with mock.patch('app.celery', None), app.app_context():
            recover_interrupted_facebook_syncs()

        with app.app_context():
            job = SyncJob.query.filter_by(id=job_id).one()
            assert job.status == 'error'
            assert job.progress_message == job.message
            assert 'bị gián đoạn' in job.progress_message
    finally:
        with app.app_context():
            SyncJob.query.filter_by(id=job_id).delete()
            db.session.commit()


def test_facebook_sync_persists_each_customer_before_fetching_next_page():
    import unittest.mock as mock
    from app import (
        Customer, FacebookInboxPage, FacebookPageSyncState, FacebookSyncCursor,
        SyncJob, User, _run_facebook_sync, db, default_organization_id,
    )

    suffix = uuid.uuid4().hex
    page_id = f'PAGE_STREAM_{suffix}'
    first_conversation_id = f'CONV_STREAM_FIRST_{suffix}'
    second_conversation_id = f'CONV_STREAM_SECOND_{suffix}'
    first_customer_id = f'CUSTOMER_STREAM_FIRST_{suffix}'
    second_customer_id = f'CUSTOMER_STREAM_SECOND_{suffix}'
    job_id = str(uuid.uuid4())
    with app.app_context():
        organization_id = default_organization_id()
        sales = User(
            organization_id=organization_id,
            username=f'stream_sales_{suffix}',
            password_hash='test-hash',
            role='sales',
        )
        db.session.add(sales)
        db.session.flush()
        db.session.add(SyncJob(
            id=job_id,
            organization_id=organization_id,
            status='queued',
            message='Queued for streaming test',
        ))
        db.session.add(FacebookInboxPage(
            organization_id=organization_id,
            page_id=page_id,
            page_name='Streaming Page',
            assigned_user_id=sales.id,
        ))
        db.session.commit()
        sales_id = sales.id

    def conversation(conversation_id, customer_id, phone):
        return {
            'id': conversation_id,
            'participants': {'data': [
                {'id': page_id, 'name': 'Streaming Page'},
                {'id': customer_id, 'name': customer_id},
            ]},
            'messages': {'data': [{
                'id': f'MESSAGE_{customer_id}',
                'from': {'id': customer_id, 'name': customer_id},
                'message': f'Liên hệ {phone}',
                'created_time': '2026-08-03T10:00:00+0000',
            }]},
        }

    first_conversation = conversation(
        first_conversation_id, first_customer_id, '0912345678',
    )
    second_conversation = conversation(
        second_conversation_id, second_customer_id, '0987654321',
    )

    def fake_fetch(endpoint, token, extra_params=None):
        if endpoint == f'{page_id}/conversations':
            return {
                'data': [first_conversation],
                'paging': {'next': 'stream-next-page'},
            }
        if endpoint == 'stream-next-page':
            customer = Customer.query.filter_by(
                organization_id=organization_id,
                facebook_id=first_customer_id,
            ).one()
            assert customer.phone == '0912345678'
            assert customer.phone_source_page_id == page_id
            assert customer.phone_source_at == datetime(2026, 8, 3, 10, 0)
            cursor = FacebookSyncCursor.query.filter_by(
                organization_id=organization_id,
                page_id=page_id,
                conversation_id=first_conversation_id,
            ).one()
            assert cursor.last_message_id == f'MESSAGE_{first_customer_id}'
            return {'data': [second_conversation], 'paging': {}}
        raise AssertionError(f'Unexpected Facebook API request: {endpoint}')

    try:
        with mock.patch('app.fetch_all_facebook_pages', return_value=[{
            'id': page_id, 'name': 'Streaming Page', 'access_token': 'tok',
        }]), \
             mock.patch(
                 'app.resolve_page_access_tokens',
                 side_effect=lambda token, pages: pages,
             ), \
             mock.patch('app.fetch_facebook_json', side_effect=fake_fetch), \
             mock.patch('app.API_RATE_DELAY', 0), \
             mock.patch.dict('os.environ', {
                 'FACEBOOK_PAGE_ACCESS_TOKEN': 'tok',
                 'FACEBOOK_SYSTEM_USER_ACCESS_TOKEN': '',
             }, clear=False):
            _run_facebook_sync(job_id)

        with app.app_context():
            job = SyncJob.query.filter_by(id=job_id).one()
            assert job.status == 'success'
            assert job.imported == 2
            second_customer = Customer.query.filter_by(
                organization_id=organization_id,
                facebook_id=second_customer_id,
            ).one()
            assert second_customer.assigned_user_id == sales_id
            assert second_customer.phone_source_page_id == page_id
            assert Customer.query.filter_by(
                organization_id=organization_id,
                facebook_id=first_customer_id,
            ).one().assigned_user_id == sales_id
            state = FacebookPageSyncState.query.filter_by(
                organization_id=organization_id,
                page_id=page_id,
            ).one()
            assert state.latest_conversation_id == first_conversation_id
    finally:
        with app.app_context():
            Customer.query.filter(
                Customer.organization_id == organization_id,
                Customer.facebook_id.in_([first_customer_id, second_customer_id]),
            ).delete(synchronize_session=False)
            FacebookSyncCursor.query.filter_by(
                organization_id=organization_id,
                page_id=page_id,
            ).delete(synchronize_session=False)
            FacebookPageSyncState.query.filter_by(
                organization_id=organization_id,
                page_id=page_id,
            ).delete(synchronize_session=False)
            FacebookInboxPage.query.filter_by(
                organization_id=organization_id,
                page_id=page_id,
            ).delete(synchronize_session=False)
            SyncJob.query.filter_by(id=job_id).delete()
            User.query.filter_by(
                organization_id=organization_id,
                username=f'stream_sales_{suffix}',
            ).delete(synchronize_session=False)
            db.session.commit()


def test_facebook_sync_skips_page_with_persistent_server_error():
    from urllib.error import HTTPError
    import unittest.mock as mock
    from app import fetch_managed_facebook_messages

    page_id = 'PAGE_AFTER_ERROR'
    pages = [
        {'id': 'PAGE_TEMP_ERROR', 'name': 'Broken Page', 'access_token': 'tok'},
        {'id': page_id, 'name': 'Working Page', 'access_token': 'tok'},
    ]

    def fake_fetch(endpoint, token, extra_params=None):
        if endpoint == 'PAGE_TEMP_ERROR/conversations':
            raise HTTPError(endpoint, 500, 'Internal Server Error', {}, None)
        if endpoint == f'{page_id}/conversations':
            return {'data': [{
                'id': 'CONV_AFTER_ERROR',
                'participants': {'data': [
                    {'id': page_id, 'name': 'Working Page'},
                    {'id': 'CUSTOMER_AFTER_ERROR', 'name': 'Customer'},
                ]},
                'messages': {'data': [{
                    'id': 'MESSAGE_AFTER_ERROR',
                    'from': {'id': 'CUSTOMER_AFTER_ERROR', 'name': 'Customer'},
                    'message': 'Gọi tôi 0912345678',
                    'created_time': '2026-08-03T10:00:00+0000',
                }]},
            }], 'paging': {}}
        raise AssertionError(f'Unexpected Facebook API request: {endpoint}')

    warnings = []
    with mock.patch('app.fetch_all_facebook_pages', return_value=pages), \
         mock.patch('app.resolve_page_access_tokens', side_effect=lambda token, value: value), \
         mock.patch('app.fetch_facebook_json', side_effect=fake_fetch), \
         mock.patch.dict('os.environ', {'FACEBOOK_PAGE_ACCESS_TOKEN': 'tok'}, clear=False):
        messages = fetch_managed_facebook_messages(
            max_pages=2,
            max_conversations_per_page=10,
            sync_warnings=warnings,
        )

    assert [message['facebook_id'] for message in messages] == ['CUSTOMER_AFTER_ERROR']
    assert warnings == ['Broken Page (HTTP 500)']


def test_facebook_customer_sync_runs_at_vietnam_schedule_hours():
    from app import next_local_facebook_sync_time

    vietnam_timezone = timezone(timedelta(hours=7))
    assert next_local_facebook_sync_time(
        datetime(2026, 8, 1, 10, 12),
    ) == datetime(2026, 8, 1, 12, 0, tzinfo=vietnam_timezone)
    assert next_local_facebook_sync_time(
        datetime(2026, 8, 1, 12, 0, tzinfo=vietnam_timezone),
    ) == datetime(2026, 8, 1, 18, 0, tzinfo=vietnam_timezone)
    assert next_local_facebook_sync_time(
        datetime(2026, 8, 1, 18, 0, tzinfo=vietnam_timezone),
    ) == datetime(2026, 8, 2, 6, 0, tzinfo=vietnam_timezone)


def test_active_sync_job_lookup_separates_customer_and_messenger_syncs():
    from app import (
        SyncJob, SYNC_TYPE_FACEBOOK_CUSTOMERS, SYNC_TYPE_MESSENGER_INBOX,
        db, default_organization_id, find_active_sync_job,
    )

    messenger_id = str(uuid.uuid4())
    customer_sync_id = str(uuid.uuid4())
    with app.app_context():
        organization_id = default_organization_id()
        db.session.add(SyncJob(
            id=messenger_id,
            organization_id=organization_id,
            sync_type=SYNC_TYPE_MESSENGER_INBOX,
            status='running',
            message='Đồng bộ hộp thư Messenger đang chạy...',
        ))
        db.session.commit()
        assert find_active_sync_job(
            organization_id, SYNC_TYPE_FACEBOOK_CUSTOMERS,
        ) is None

        db.session.add(SyncJob(
            id=customer_sync_id,
            organization_id=organization_id,
            sync_type=SYNC_TYPE_FACEBOOK_CUSTOMERS,
            status='running',
            message='Page 1/7: đã quét 25 cuộc hội thoại',
        ))
        db.session.commit()
        active_customer_sync = find_active_sync_job(
            organization_id, SYNC_TYPE_FACEBOOK_CUSTOMERS,
        )
        assert active_customer_sync.id == customer_sync_id
    with app.app_context():
        SyncJob.query.filter(
            SyncJob.id.in_([messenger_id, customer_sync_id]),
        ).delete(synchronize_session=False)
        db.session.commit()


def test_customer_sync_can_start_while_messenger_sync_is_running():
    from app import (
        SyncJob, SYNC_TYPE_MESSENGER_INBOX, db, default_organization_id,
        start_facebook_customer_sync,
    )

    messenger_id = str(uuid.uuid4())
    with app.app_context():
        organization_id = default_organization_id()
        db.session.add(SyncJob(
            id=messenger_id,
            organization_id=organization_id,
            sync_type=SYNC_TYPE_MESSENGER_INBOX,
            status='running',
            message='Đồng bộ hộp thư Messenger đang chạy...',
        ))
        db.session.commit()

        with mock.patch('app.get_facebook_token', return_value='test-token'), \
             mock.patch('app.threading.Thread') as thread:
            job, started = start_facebook_customer_sync(organization_id)

        assert started is True
        assert job.sync_type == 'facebook_customers'
        thread.assert_called_once()
        SyncJob.query.filter(
            SyncJob.id.in_([messenger_id, job.id]),
        ).delete(synchronize_session=False)
        db.session.commit()


def test_sync_job_migration_adds_type_and_identifies_messenger_jobs():
    from sqlalchemy import create_engine, inspect, text
    from app import ensure_sync_job_columns

    engine = create_engine('sqlite:///:memory:')
    try:
        with engine.begin() as connection:
            connection.execute(text(
                'CREATE TABLE sync_job ('
                'id VARCHAR(36) PRIMARY KEY, status VARCHAR(20), message TEXT, '
                'progress_current INTEGER NOT NULL DEFAULT 0, '
                'progress_total INTEGER NOT NULL DEFAULT 0, '
                'progress_message VARCHAR(300))'
            ))
            connection.execute(text(
                'INSERT INTO sync_job (id, status, message, progress_message) '
                'VALUES (:id, :status, :message, :progress_message)'
            ), {
                'id': 'messenger-job',
                'status': 'running',
                'message': 'Đồng bộ hộp thư Messenger: Page 3/7',
                'progress_message': 'Đồng bộ hộp thư Messenger: Page 3/7',
            })

        ensure_sync_job_columns(engine)

        columns = {
            column['name']
            for column in inspect(engine).get_columns('sync_job')
        }
        with engine.connect() as connection:
            sync_type = connection.execute(text(
                'SELECT sync_type FROM sync_job WHERE id = :id'
            ), {'id': 'messenger-job'}).scalar_one()
        assert 'sync_type' in columns
        assert sync_type == 'messenger_inbox'
    finally:
        engine.dispose()


def test_fetch_managed_facebook_messages_batches_conversations_per_request():
    import unittest.mock as mock
    from app import fetch_managed_facebook_messages

    page_id = 'PAGE_SERIAL'
    calls = []

    def conversation(index):
        customer_id = f'CUST_SERIAL_{index}'
        return {
            'id': f'CONV_SERIAL_{index}',
            'participants': {'data': [
                {'id': page_id, 'name': 'My Page'},
                {'id': customer_id, 'name': f'Customer {index}'},
            ]},
            'messages': {'data': [{
                'from': {'id': customer_id, 'name': f'Customer {index}'},
                'message': f'Số 09{700000000 + index}',
            }]},
        }

    def fake_fetch(endpoint, token, extra_params=None):
        if endpoint == 'me/accounts':
            return {'data': [{'id': page_id, 'name': 'My Page', 'access_token': 'tok'}]}
        if endpoint == f'{page_id}/conversations':
            calls.append((endpoint, extra_params))
            return {'data': [conversation(1)], 'paging': {'next': 'serial-next'}}
        if endpoint == 'serial-next':
            calls.append((endpoint, extra_params))
            return {'data': [conversation(2)], 'paging': {}}
        return {}

    with mock.patch('app.fetch_facebook_json', side_effect=fake_fetch), \
         mock.patch.dict('os.environ', {'FACEBOOK_PAGE_ACCESS_TOKEN': 'tok'}, clear=False):
        results = fetch_managed_facebook_messages(max_pages=1, max_conversations_per_page=2)

    assert [call[0] for call in calls] == [f'{page_id}/conversations', 'serial-next']
    assert all(call[1]['limit'] == '25' for call in calls)
    assert [result['facebook_id'] for result in results] == ['CUST_SERIAL_1', 'CUST_SERIAL_2']


def test_fetch_managed_facebook_messages_scans_all_managed_pages_by_default():
    import unittest.mock as mock
    from app import fetch_managed_facebook_messages

    pages = [
        {"id": f"PAGE_{index}", "name": f"Page {index}", "access_token": f"tok_{index}"}
        for index in range(6)
    ]

    def fake_fetch(endpoint, token, extra_params=None):
        if endpoint == "me/accounts":
            return {"data": pages}
        page = next((item for item in pages if endpoint == f"{item['id']}/conversations"), None)
        if page:
            index = page["id"].split("_")[-1]
            return {"data": [{
                "id": f"CONV_{index}",
                "participants": {"data": [
                    {"id": page["id"], "name": page["name"]},
                    {"id": f"CUSTOMER_{index}", "name": f"Customer {index}"},
                ]},
                "messages": {"data": [{
                    "from": {"id": f"CUSTOMER_{index}", "name": f"Customer {index}"},
                    "message": f"Gọi tôi 09{70000000 + int(index)}",
                    "created_time": "2026-08-01T10:00:00+0000",
                }]},
            }], "paging": {}}
        return {}

    with mock.patch("app.fetch_facebook_json", side_effect=fake_fetch), \
         mock.patch.dict("os.environ", {"FACEBOOK_PAGE_ACCESS_TOKEN": "tok"}, clear=False):
        results = fetch_managed_facebook_messages(max_conversations_per_page=10)

    assert {result["page_name"] for result in results} == {page["name"] for page in pages}


def test_fetch_managed_facebook_messages_returns_conversations_without_phone_for_rescan():
    import unittest.mock as mock
    from app import fetch_managed_facebook_messages

    page_id = "PAGE_NO_PHONE"
    conversations = [{
        "id": "CONV_EMPTY",
        "participants": {"data": [
            {"id": page_id, "name": "My Page"},
            {"id": "CUST_X", "name": "Khách không số"},
        ]},
        "messages": {"data": [
            {"from": {"id": "CUST_X", "name": "Khách không số"}, "message": "Xin chào tôi ở quận 7", "created_time": "2026-08-01T10:00:00+0000"},
        ]},
    }]

    def fake_fetch(endpoint, token, extra_params=None):
        if endpoint == "me/accounts":
            return {"data": [{"id": page_id, "name": "My Page", "access_token": "tok"}]}
        if endpoint == f"{page_id}/conversations":
            return {"data": conversations, "paging": {}}
        return {}

    with mock.patch("app.fetch_facebook_json", side_effect=fake_fetch), \
         mock.patch.dict("os.environ", {"FACEBOOK_PAGE_ACCESS_TOKEN": "tok"}, clear=False):
        results = fetch_managed_facebook_messages(max_pages=1, max_conversations_per_page=10)

    assert len(results) == 1
    assert results[0]['facebook_id'] == 'CUST_X'
    assert results[0]['phone'] == ''


def test_sync_can_disable_customer_profile_requests():
    import unittest.mock as mock
    from app import fetch_managed_facebook_messages

    page_id = "PAGE_PROFILE"
    customer_id = "34683375887973748"
    calls = []

    def fake_fetch(endpoint, token, extra_params=None):
        calls.append(endpoint)
        if endpoint == "me/accounts":
            return {"data": [{"id": page_id, "name": "My Page", "access_token": "tok"}]}
        if endpoint == f"{page_id}/conversations":
            return {"data": [{
                "id": "CONV_PROFILE",
                "participants": {"data": [
                    {"id": page_id, "name": "My Page"},
                    {"id": customer_id, "name": "Customer"},
                ]},
                "messages": {"data": [{
                    "from": {"id": customer_id, "name": "Customer"},
                    "message": "Số điện thoại 0987654321",
                    "created_time": "2026-08-01T10:00:00+0000",
                }]},
            }], "paging": {}}
        if endpoint == customer_id:
            raise AssertionError("Customer profile endpoint must not be called")
        return {}

    with mock.patch("app.fetch_facebook_json", side_effect=fake_fetch), \
         mock.patch.dict("os.environ", {
             "FACEBOOK_PAGE_ACCESS_TOKEN": "tok",
             "FACEBOOK_FETCH_PROFILE": "false",
         }, clear=False):
        results = fetch_managed_facebook_messages(max_pages=1, max_conversations_per_page=10)

    assert len(results) == 1
    assert customer_id not in calls


def test_customer_profile_fetch_is_enabled_by_default(monkeypatch):
    from app import should_fetch_facebook_profiles

    monkeypatch.delenv('FACEBOOK_FETCH_PROFILE', raising=False)
    assert should_fetch_facebook_profiles() is True


def test_sync_uses_customer_profile_location_when_message_has_no_location():
    import unittest.mock as mock
    from app import fetch_managed_facebook_messages

    page_id = "PAGE_PROFILE_LOCATION"
    customer_id = "CUSTOMER_PROFILE_LOCATION"

    def fake_fetch(endpoint, token, extra_params=None):
        if endpoint == "me/accounts":
            return {"data": [{"id": page_id, "name": "My Page", "access_token": "tok"}]}
        if endpoint == f"{page_id}/conversations":
            return {"data": [{
                "id": "CONV_PROFILE_LOCATION",
                "participants": {"data": [
                    {"id": page_id, "name": "My Page"},
                    {"id": customer_id, "name": "Customer"},
                ]},
                "messages": {"data": [{
                    "from": {"id": customer_id, "name": "Customer"},
                    "message": "Số điện thoại 0987654321",
                    "created_time": "2026-08-01T10:00:00+0000",
                }]},
            }], "paging": {}}
        if endpoint == customer_id:
            assert "location" in (extra_params or {}).get("fields", "")
            return {"location": {"name": "Đà Nẵng"}}
        return {}

    with mock.patch("app.fetch_facebook_json", side_effect=fake_fetch), \
         mock.patch.dict("os.environ", {
             "FACEBOOK_PAGE_ACCESS_TOKEN": "tok",
             "FACEBOOK_FETCH_PROFILE": "true",
         }, clear=False):
        results = fetch_managed_facebook_messages(max_pages=1, max_conversations_per_page=10)

    assert results[0]["location"] == "Đà Nẵng"


def test_sync_prefers_message_location_over_customer_profile_location():
    import unittest.mock as mock
    from app import fetch_managed_facebook_messages

    page_id = "PAGE_LOCATION_PRIORITY"
    customer_id = "CUSTOMER_LOCATION_PRIORITY"

    def fake_fetch(endpoint, token, extra_params=None):
        if endpoint == "me/accounts":
            return {"data": [{"id": page_id, "name": "My Page", "access_token": "tok"}]}
        if endpoint == f"{page_id}/conversations":
            return {"data": [{
                "id": "CONV_LOCATION_PRIORITY",
                "participants": {"data": [
                    {"id": page_id, "name": "My Page"},
                    {"id": customer_id, "name": "Customer"},
                ]},
                "messages": {"data": [{
                    "from": {"id": customer_id, "name": "Customer"},
                    "message": "Tôi ở Hà Nội, số 0987654321",
                    "created_time": "2026-08-01T10:00:00+0000",
                }]},
            }], "paging": {}}
        if endpoint == customer_id:
            return {"location": {"name": "Đà Nẵng"}}
        return {}

    with mock.patch("app.fetch_facebook_json", side_effect=fake_fetch), \
         mock.patch.dict("os.environ", {
             "FACEBOOK_PAGE_ACCESS_TOKEN": "tok",
             "FACEBOOK_FETCH_PROFILE": "true",
         }, clear=False):
        results = fetch_managed_facebook_messages(max_pages=1, max_conversations_per_page=10)

    assert results[0]["location"] == "Hà Nội"


def test_sync_uses_profile_location_when_message_has_no_known_region():
    import unittest.mock as mock
    from app import fetch_managed_facebook_messages

    page_id = 'PAGE_PROFILE_REGION'
    customer_id = 'CUSTOMER_PROFILE_REGION'

    def fake_fetch(endpoint, token, extra_params=None):
        if endpoint == 'me/accounts':
            return {'data': [{'id': page_id, 'name': 'My Page', 'access_token': 'tok'}]}
        if endpoint == f'{page_id}/conversations':
            return {'data': [{
                'id': 'CONV_PROFILE_REGION',
                'participants': {'data': [
                    {'id': page_id, 'name': 'My Page'},
                    {'id': customer_id, 'name': 'Customer'},
                ]},
                'messages': {'data': [{
                    'from': {'id': customer_id, 'name': 'Customer'},
                    'message': 'Chào shop, em muốn đặt hàng',
                    'created_time': '2026-08-01T10:00:00+0000',
                }]},
            }], 'paging': {}}
        if endpoint == customer_id:
            return {'location': {'name': 'Ninh Bình'}}
        return {}

    with mock.patch('app.fetch_facebook_json', side_effect=fake_fetch), \
         mock.patch.dict('os.environ', {
             'FACEBOOK_PAGE_ACCESS_TOKEN': 'tok',
             'FACEBOOK_FETCH_PROFILE': 'true',
         }, clear=False):
        results = fetch_managed_facebook_messages(max_pages=1, max_conversations_per_page=10)

    assert results[0]['location'] == 'Ninh Bình'


def test_sync_counts_failed_profile_requests_against_api_limit():
    import unittest.mock as mock
    from app import MAX_API_CALLS_PER_SYNC, fetch_managed_facebook_messages
    from urllib.error import HTTPError

    page_id = "PAGE_PROFILE_FAILURES"
    api_limit = 10
    conversations = [{
        "id": f"CONV_PROFILE_FAILURE_{index}",
        "participants": {"data": [
            {"id": page_id, "name": "My Page"},
            {"id": f"CUSTOMER_{index}", "name": f"Customer {index}"},
        ]},
        "messages": {"data": [{
            "from": {"id": f"CUSTOMER_{index}", "name": f"Customer {index}"},
            "message": f"Số điện thoại 09876543{index:02d}",
            "created_time": "2026-08-01T10:00:00+0000",
        }]},
    } for index in range(api_limit + 5)]
    profile_calls = 0

    def fake_fetch(endpoint, token, extra_params=None):
        nonlocal profile_calls
        if endpoint == "me/accounts":
            return {"data": [{"id": page_id, "name": "My Page", "access_token": "tok"}]}
        if endpoint == f"{page_id}/conversations":
            return {"data": [conversations[0]], "paging": {"next": "profile-next-1"}}
        if endpoint.startswith("profile-next-"):
            index = int(endpoint.rsplit("-", 1)[1])
            return {"data": [conversations[index]], "paging": {"next": f"profile-next-{index + 1}"} if index < api_limit + 4 else {}}
        profile_calls += 1
        raise HTTPError(endpoint, 403, "Forbidden", {}, None)

    with mock.patch("app.fetch_facebook_json", side_effect=fake_fetch), \
         mock.patch.dict("os.environ", {
            "FACEBOOK_PAGE_ACCESS_TOKEN": "tok",
            "FACEBOOK_FETCH_PROFILE": "true",
            "FACEBOOK_SYNC_API_CALL_LIMIT": str(api_limit),
        }, clear=False):
        results = fetch_managed_facebook_messages(max_pages=1, max_conversations_per_page=500)

    assert profile_calls + 1 <= api_limit
    assert len(results) == api_limit // 2


def test_sync_ignores_malformed_customer_profile_response():
    import unittest.mock as mock
    from app import fetch_managed_facebook_messages

    page_id = "PAGE_MALFORMED_PROFILE"
    customer_id = "CUSTOMER_MALFORMED_PROFILE"

    def fake_fetch(endpoint, token, extra_params=None):
        if endpoint == "me/accounts":
            return {"data": [{"id": page_id, "name": "My Page", "access_token": "tok"}]}
        if endpoint == f"{page_id}/conversations":
            return {"data": [{
                "id": "CONV_MALFORMED_PROFILE",
                "participants": {"data": [
                    {"id": page_id, "name": "My Page"},
                    {"id": customer_id, "name": "Customer"},
                ]},
                "messages": {"data": [{
                    "from": {"id": customer_id, "name": "Customer"},
                    "message": "Số điện thoại 0987654321",
                    "created_time": "2026-08-01T10:00:00+0000",
                }]},
            }], "paging": {}}
        if endpoint == customer_id:
            return {"location": {"name": 12345}}
        return {}

    with mock.patch("app.fetch_facebook_json", side_effect=fake_fetch), \
         mock.patch.dict("os.environ", {
             "FACEBOOK_PAGE_ACCESS_TOKEN": "tok",
             "FACEBOOK_FETCH_PROFILE": "true",
         }, clear=False):
        results = fetch_managed_facebook_messages(max_pages=1, max_conversations_per_page=10)

    assert len(results) == 1
    assert results[0]["location"] == ""
