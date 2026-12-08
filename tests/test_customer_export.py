import csv
import io
import uuid

from app import Customer, User, app, db
from auth_helpers import login_admin
from werkzeug.security import generate_password_hash


def test_customer_csv_export_uses_search_filter_and_neutralizes_formulas():
    suffix = uuid.uuid4().hex
    formula_name = f'=HYPERLINK("https://example.test","{suffix}")'
    client = login_admin(app.test_client())

    with app.app_context():
        admin = User.query.filter_by(username='test_admin').one()
        matching = Customer(
            name=formula_name,
            organization_id=admin.organization_id,
            phone='+84901234567',
        )
        excluded = Customer(
            name=f'Unrelated customer {uuid.uuid4().hex}',
            organization_id=admin.organization_id,
        )
        db.session.add_all([matching, excluded])
        db.session.commit()
        matching_id, excluded_id = matching.id, excluded.id

    try:
        response = client.get(
            '/customers/export.csv',
            query_string={'q': suffix, 'sort': 'page'},
        )
        assert response.status_code == 200
        assert response.mimetype == 'text/csv'
        assert 'attachment; filename=crm_customers.csv' in response.headers['Content-Disposition']

        rows = list(csv.reader(io.StringIO(response.get_data(as_text=True).lstrip('\ufeff'))))
        assert rows[0][0:3] == ['Mã khách', 'Tên khách', 'Số điện thoại']
        assert [row[1] for row in rows[1:]] == ["'" + formula_name]
        assert all('Unrelated customer' not in row[1] for row in rows[1:])
    finally:
        with app.app_context():
            for customer_id in (matching_id, excluded_id):
                customer = db.session.get(Customer, customer_id)
                if customer:
                    db.session.delete(customer)
            db.session.commit()


def test_sales_customer_csv_export_contains_only_assigned_customers():
    suffix = uuid.uuid4().hex
    username = f'export_sales_{suffix}'
    client = app.test_client()

    with app.app_context():
        admin = User.query.filter_by(username='test_admin').one()
        sales = User(
            username=username,
            password_hash=generate_password_hash('ExportSalesPass123!'),
            role='sales',
            organization_id=admin.organization_id,
        )
        db.session.add(sales)
        db.session.flush()
        assigned = Customer(
            name=f'Assigned export {suffix}',
            organization_id=admin.organization_id,
            assigned_user_id=sales.id,
        )
        unassigned = Customer(
            name=f'Private export {suffix}',
            organization_id=admin.organization_id,
        )
        db.session.add_all([assigned, unassigned])
        db.session.commit()
        sales_id = sales.id
        customer_ids = (assigned.id, unassigned.id)

    try:
        login_response = client.post(
            '/login',
            data={'username': username, 'password': 'ExportSalesPass123!'},
        )
        assert login_response.status_code == 302
        response = client.get('/customers/export.csv')
        assert response.status_code == 200
        csv_text = response.get_data(as_text=True).lstrip('\ufeff')
        assert f'Assigned export {suffix}' in csv_text
        assert f'Private export {suffix}' not in csv_text
    finally:
        with app.app_context():
            for customer_id in customer_ids:
                customer = db.session.get(Customer, customer_id)
                if customer:
                    db.session.delete(customer)
            sales = db.session.get(User, sales_id)
            if sales:
                db.session.delete(sales)
            db.session.commit()
