from datetime import datetime, timedelta
import uuid

from app import Customer, User, app, db, default_organization_id
from auth_helpers import login_admin


def test_monthly_location_report_drills_into_customers_and_accepts_dates():
    suffix = uuid.uuid4().hex[:12]
    target_location = f'Province-{suffix}'
    customer_names = [f'Location customer {suffix}-{index}' for index in range(2)]
    other_location_name = f'Other location customer {suffix}'
    previous_month_name = f'Previous month customer {suffix}'
    now = datetime.utcnow()
    month_start = datetime(now.year, now.month, 1)
    previous_month_date = month_start - timedelta(days=1)
    client = login_admin(app.test_client())

    with app.app_context():
        admin = User.query.filter_by(username='test_admin').first()
        organization_id = (
            admin.organization_id if admin and admin.organization_id
            else default_organization_id()
        )
        customers = [
            Customer(
                name=name,
                organization_id=organization_id,
                location=target_location,
                created_at=now,
            )
            for name in customer_names
        ]
        customers.extend([
            Customer(
                name=other_location_name,
                organization_id=organization_id,
                location=f'Other-{suffix}',
                created_at=now,
            ),
            Customer(
                name=previous_month_name,
                organization_id=organization_id,
                location=target_location,
                created_at=previous_month_date,
            ),
        ])
        db.session.add_all(customers)
        db.session.commit()
        customer_ids = [customer.id for customer in customers]

    try:
        response = client.get('/reports/customers/locations')
        assert response.status_code == 200
        report = response.get_data(as_text=True)
        assert target_location in report
        assert f'location={target_location}' in report

        location_response = client.get(
            f'/reports/customers/locations?location={target_location}'
        )
        assert location_response.status_code == 200
        location_page = location_response.get_data(as_text=True)
        for customer_name in customer_names:
            assert customer_name in location_page
        assert other_location_name not in location_page
        assert previous_month_name not in location_page

        custom_range = (
            f'/reports/customers/locations?location={target_location}'
            f'&start={previous_month_date.date().isoformat()}'
            f'&end={now.date().isoformat()}'
        )
        custom_response = client.get(custom_range)
        assert custom_response.status_code == 200
        custom_page = custom_response.get_data(as_text=True)
        assert previous_month_name in custom_page
        assert f'value="{previous_month_date.date().isoformat()}"' in custom_page
        assert f'value="{now.date().isoformat()}"' in custom_page
    finally:
        with app.app_context():
            for customer_id in customer_ids:
                customer = db.session.get(Customer, customer_id)
                if customer:
                    db.session.delete(customer)
            db.session.commit()
