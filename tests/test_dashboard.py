from datetime import datetime, timedelta
import re
import uuid

from app import (
    Customer, Order, Reminder, User, _dashboard_customer_daily_change,
    _dashboard_customer_trend, _dashboard_local_date,
    _dashboard_utc_start_for_local_date, app, db, default_organization_id,
)
from auth_helpers import login_admin


def test_dashboard_keeps_order_statistics_without_listing_order_rows():
    suffix = uuid.uuid4().hex[:12]
    customer_name = f'Dashboard customer {suffix}'
    order_code = f'DASH-{suffix}'
    with app.app_context():
        admin = User.query.filter_by(username='test_admin').first()
        organization_id = (
            admin.organization_id if admin and admin.organization_id
            else default_organization_id()
        )
        baseline_revenue = sum(
            amount for (amount,) in Order.query.join(Customer).filter(
                Order.organization_id == organization_id,
                Customer.organization_id == organization_id,
            ).with_entities(Order.total_amount).all()
        )
        customer = Customer(
            name=customer_name,
            organization_id=organization_id,
            source='dashboard_test',
        )
        db.session.add(customer)
        db.session.flush()
        order = Order(
            organization_id=organization_id,
            customer_id=customer.id,
            code=order_code,
            total_amount=123456,
            paid_amount=23000,
            status='Mới',
        )
        db.session.add(order)
        db.session.commit()
        customer_id, order_id = customer.id, order.id

    try:
        client = login_admin(app.test_client())
        response = client.get('/')
        assert response.status_code == 200
        page = response.get_data(as_text=True)
        assert 'Khách mới hôm nay' in page
        assert 'Khách mới tháng này' not in page
        assert 'Đơn hàng tháng này' in page
        assert 'Thống kê theo nguồn' in page
        assert 'Thống kê đơn hàng theo trạng thái' in page
        assert 'Đơn hàng mới cập nhật' not in page
        assert 'Khách hàng mới cập nhật' in page
        assert 'href="/reports/customers"' in page
        assert 'href="/reports/customers/phones"' in page
        assert 'href="/reports/customers/locations"' in page
        assert 'dashboard_test' in page
        assert customer_name in page
        assert order_code not in page
        assert f'{baseline_revenue + 123456:,.0f} đ' in page
    finally:
        with app.app_context():
            order = db.session.get(Order, order_id)
            if order:
                db.session.delete(order)
            customer = db.session.get(Customer, customer_id)
            if customer:
                db.session.delete(customer)
            db.session.commit()


def test_dashboard_daily_customer_kpi_counts_today_and_compares_yesterday():
    suffix = uuid.uuid4().hex[:12]
    client = login_admin(app.test_client())
    now = datetime.utcnow()
    local_today = _dashboard_local_date(now)
    today_start = _dashboard_utc_start_for_local_date(local_today)
    yesterday_start = _dashboard_utc_start_for_local_date(
        local_today - timedelta(days=1),
    )

    with app.app_context():
        admin = User.query.filter_by(username='test_admin').first()
        organization_id = (
            admin.organization_id if admin and admin.organization_id
            else default_organization_id()
        )
        organization_customers = Customer.query.filter_by(
            organization_id=organization_id,
        )
        baseline_today = organization_customers.filter(
            Customer.created_at >= today_start,
            Customer.created_at < today_start + timedelta(days=1),
        ).count()
        baseline_yesterday = organization_customers.filter(
            Customer.created_at >= yesterday_start,
            Customer.created_at < today_start,
        ).count()
        customers = [
            Customer(
                name=f'Daily dashboard customer {suffix}-{index}',
                organization_id=organization_id,
                source='dashboard_daily_test',
                created_at=(
                    today_start + timedelta(hours=6, minutes=24)
                    if index == 0 else now
                ),
            )
            for index in range(2)
        ]
        customers.append(Customer(
            name=f'Daily dashboard customer {suffix}-yesterday',
            organization_id=organization_id,
            source='dashboard_daily_test',
            created_at=yesterday_start + timedelta(hours=12),
        ))
        db.session.add_all(customers)
        db.session.commit()
        customer_ids = [customer.id for customer in customers]

    try:
        response = client.get('/')
        assert response.status_code == 200
        page = response.get_data(as_text=True)
        match = re.search(
            r'<div class="kpi-label">Khách mới hôm nay</div>\s*'
            r'<div class="kpi-value">([\d,]+)</div>\s*'
            r'<div class="small ([^"]+) mt-1">([^<]+)</div>',
            page,
        )
        assert match
        assert int(match.group(1).replace(',', '')) == baseline_today + 2
        expected_change, expected_class = _dashboard_customer_daily_change(
            baseline_today + 2, baseline_yesterday + 1,
        )
        assert match.group(2) == expected_class
        assert match.group(3) == expected_change
    finally:
        with app.app_context():
            for customer_id in customer_ids:
                customer = db.session.get(Customer, customer_id)
                if customer:
                    db.session.delete(customer)
            db.session.commit()


def test_dashboard_customer_trend_counts_early_morning_as_vietnam_today():
    suffix = uuid.uuid4().hex[:12]
    now = datetime.utcnow()
    local_today = _dashboard_local_date(now)
    today_start = _dashboard_utc_start_for_local_date(local_today)

    with app.app_context():
        admin = User.query.filter_by(username='test_admin').first()
        organization_id = (
            admin.organization_id if admin and admin.organization_id
            else default_organization_id()
        )
        customer = Customer(
            name=f'Dashboard Vietnam timezone {suffix}',
            organization_id=organization_id,
            source=f'dashboard_vn_tz_{suffix}',
            created_at=today_start + timedelta(hours=6, minutes=24),
        )
        db.session.add(customer)
        db.session.commit()
        customer_id = customer.id
        trend = _dashboard_customer_trend(
            Customer.query.filter_by(
                organization_id=organization_id,
                source=f'dashboard_vn_tz_{suffix}',
            ),
            'day',
            local_today,
        )

    try:
        assert trend[-1]['label'] == local_today.strftime('%d/%m/%Y')
        assert trend[-1]['count'] == 1
    finally:
        with app.app_context():
            customer = db.session.get(Customer, customer_id)
            if customer:
                db.session.delete(customer)
            db.session.commit()


def test_dashboard_daily_customer_change_handles_zero_and_direction():
    assert _dashboard_customer_daily_change(4, 2) == (
        'Tăng 2 khách mới (100%) so với hôm qua',
        'text-success',
    )
    assert _dashboard_customer_daily_change(2, 4) == (
        'Giảm 2 khách mới (50%) so với hôm qua',
        'text-danger',
    )
    assert _dashboard_customer_daily_change(3, 0) == (
        'Tăng 3 khách mới so với hôm qua',
        'text-success',
    )
    assert _dashboard_customer_daily_change(0, 0) == (
        'Không đổi so với hôm qua',
        'text-secondary',
    )


def test_dashboard_shows_all_pending_reminders_on_overview():
    suffix = uuid.uuid4().hex[:12]
    client = login_admin(app.test_client())

    with app.app_context():
        admin = User.query.filter_by(username='test_admin').first()
        organization_id = (
            admin.organization_id if admin and admin.organization_id
            else default_organization_id()
        )
        customer = Customer(
            name=f'Dashboard reminder customer {suffix}',
            organization_id=organization_id,
            source='dashboard_reminder_test',
        )
        db.session.add(customer)
        db.session.flush()
        reminders = [
            Reminder(
                organization_id=organization_id,
                customer_id=customer.id,
                title=f'Dashboard pending reminder {suffix}-{index}',
                status='pending',
            )
            for index in range(7)
        ]
        completed_reminder = Reminder(
            organization_id=organization_id,
            customer_id=customer.id,
            title=f'Dashboard completed reminder {suffix}',
            status='done',
        )
        db.session.add_all([*reminders, completed_reminder])
        db.session.commit()
        customer_id = customer.id
        reminder_ids = [reminder.id for reminder in reminders]
        reminder_ids.append(completed_reminder.id)

    try:
        response = client.get('/')
        assert response.status_code == 200
        page = response.get_data(as_text=True)
        for index in range(7):
            assert f'Dashboard pending reminder {suffix}-{index}' in page
        assert f'Dashboard completed reminder {suffix}' not in page
    finally:
        with app.app_context():
            for reminder_id in reminder_ids:
                reminder = db.session.get(Reminder, reminder_id)
                if reminder:
                    db.session.delete(reminder)
            customer = db.session.get(Customer, customer_id)
            if customer:
                db.session.delete(customer)
            db.session.commit()


def test_dashboard_customer_trend_chart_supports_day_week_and_month():
    client = login_admin(app.test_client())
    expected_bucket_counts = {
        'day': 14,
        'week': 12,
        'month': 12,
    }
    period_labels = {
        'day': 'ngày',
        'week': 'tuần',
        'month': 'tháng',
    }

    for period, expected_count in expected_bucket_counts.items():
        response = client.get(f'/?customer_period={period}')
        assert response.status_code == 200
        page = response.get_data(as_text=True)
        assert (
            f'aria-label="Biểu đồ tăng giảm khách hàng theo '
            f'{period_labels[period]}"'
        ) in page
        assert page.count('class="customer-bar-column"') == expected_count
        assert 'customer-trend-delta' in page
        assert re.search(
            rf'href="/\?customer_period={period}"\s+aria-current="page"',
            page,
        )


def test_customer_statistics_groups_new_customers_for_each_period():
    suffix = uuid.uuid4().hex[:12]
    customer_name = f'Customer statistics {suffix}'
    now = datetime.utcnow()
    client = login_admin(app.test_client())
    period_labels = {
        'day': now.strftime('%d/%m/%Y'),
        'week': 'Tuần từ ' + (now - timedelta(days=now.weekday())).strftime('%d/%m/%Y'),
        'month': now.strftime('%m/%Y'),
        'year': now.strftime('%Y'),
    }

    def period_count(page, label):
        match = re.search(
            rf'<th scope="row">{re.escape(label)}</th>\s*'
            r'<td class="text-end fw-semibold">([\d,]+)</td>',
            page,
        )
        assert match, f'Missing statistics row for {label}'
        return int(match.group(1).replace(',', ''))

    baseline_counts = {}
    for period, label in period_labels.items():
        response = client.get(f'/reports/customers?period={period}')
        assert response.status_code == 200
        baseline_counts[period] = period_count(response.get_data(as_text=True), label)

    with app.app_context():
        admin = User.query.filter_by(username='test_admin').first()
        organization_id = admin.organization_id if admin else default_organization_id()
        customer = Customer(
            name=customer_name,
            organization_id=organization_id,
            source='statistics_test',
            created_at=now,
        )
        db.session.add(customer)
        db.session.commit()
        customer_id = customer.id

    try:
        for period, label in period_labels.items():
            response = client.get(f'/reports/customers?period={period}')
            assert response.status_code == 200
            page = response.get_data(as_text=True)
            assert period_count(page, label) == baseline_counts[period] + 1
    finally:
        with app.app_context():
            customer = db.session.get(Customer, customer_id)
            if customer:
                db.session.delete(customer)
            db.session.commit()


def test_customer_statistics_accepts_a_specific_date_range():
    suffix = uuid.uuid4().hex[:12]
    customer_name = f'Customer custom range {suffix}'
    client = login_admin(app.test_client())
    end_date = datetime.utcnow().date() - timedelta(days=1)
    start_date = end_date - timedelta(days=4)
    customer_date = start_date + timedelta(days=2)
    url = (
        f'/reports/customers?period=day&start={start_date.isoformat()}'
        f'&end={end_date.isoformat()}'
    )
    label = customer_date.strftime('%d/%m/%Y')

    def period_count(page):
        match = re.search(
            rf'<th scope="row">{re.escape(label)}</th>\s*'
            r'<td class="text-end fw-semibold">([\d,]+)</td>',
            page,
        )
        assert match, f'Missing statistics row for {label}'
        return int(match.group(1).replace(',', ''))

    before = client.get(url)
    assert before.status_code == 200
    baseline_count = period_count(before.get_data(as_text=True))

    with app.app_context():
        admin = User.query.filter_by(username='test_admin').first()
        customer = Customer(
            name=customer_name,
            organization_id=admin.organization_id if admin else default_organization_id(),
            source='statistics_test',
            created_at=datetime.combine(customer_date, datetime.min.time()),
        )
        db.session.add(customer)
        db.session.commit()
        customer_id = customer.id

    try:
        response = client.get(url)
        assert response.status_code == 200
        page = response.get_data(as_text=True)
        assert period_count(page) == baseline_count + 1
        assert f'value="{start_date.isoformat()}"' in page
        assert f'value="{end_date.isoformat()}"' in page
        assert 'customer-bar-chart' in page
        assert 'class="customer-bar' in page
    finally:
        with app.app_context():
            customer = db.session.get(Customer, customer_id)
            if customer:
                db.session.delete(customer)
            db.session.commit()


def test_phone_customer_report_groups_and_drills_into_customer_lists():
    suffix = uuid.uuid4().hex[:12]
    page_name = f'Page-{suffix}'
    phone_customer_names = [f'Phone customer {suffix}-{index}' for index in range(2)]
    no_phone_name = f'No phone customer {suffix}'
    other_page_name = f'Other page customer {suffix}'
    client = login_admin(app.test_client())

    with app.app_context():
        admin = User.query.filter_by(username='test_admin').first()
        organization_id = (
            admin.organization_id if admin and admin.organization_id
            else default_organization_id()
        )
        sales_user = User(
            username=f'phone_stats_{suffix}',
            password_hash='unused',
            role='sales',
            organization_id=organization_id,
        )
        db.session.add(sales_user)
        db.session.flush()
        sales_user_id = sales_user.id
        customers = [
            Customer(
                name=phone_customer_names[index],
                organization_id=organization_id,
                phone=f'090000{index}{suffix[:4]}',
                page_name=page_name,
                assigned_user_id=sales_user_id,
            )
            for index in range(2)
        ]
        customers.extend([
            Customer(
                name=no_phone_name,
                organization_id=organization_id,
                page_name=page_name,
                assigned_user_id=sales_user_id,
            ),
            Customer(
                name=other_page_name,
                organization_id=organization_id,
                phone='0900009999',
                page_name=f'Other-{suffix}',
            ),
        ])
        db.session.add_all(customers)
        db.session.commit()
        customer_ids = [customer.id for customer in customers]

    try:
        response = client.get('/reports/customers/phones')
        assert response.status_code == 200
        report = response.get_data(as_text=True)
        assert f'page_name={page_name}' in report
        assert f'sales_user_id={sales_user_id}' in report
        assert no_phone_name not in report

        page_response = client.get(
            f'/reports/customers/phones?page_name={page_name}'
        )
        assert page_response.status_code == 200
        page_detail = page_response.get_data(as_text=True)
        for customer_name in phone_customer_names:
            assert customer_name in page_detail
        assert no_phone_name not in page_detail
        assert other_page_name not in page_detail

        sales_response = client.get(
            f'/reports/customers/phones?sales_user_id={sales_user_id}'
        )
        assert sales_response.status_code == 200
        sales_detail = sales_response.get_data(as_text=True)
        for customer_name in phone_customer_names:
            assert customer_name in sales_detail
        assert no_phone_name not in sales_detail
        assert other_page_name not in sales_detail
    finally:
        with app.app_context():
            for customer_id in customer_ids:
                customer = db.session.get(Customer, customer_id)
                if customer:
                    db.session.delete(customer)
            sales_user = db.session.get(User, sales_user_id)
            if sales_user:
                db.session.delete(sales_user)
            db.session.commit()
