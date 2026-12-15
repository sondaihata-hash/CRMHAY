from datetime import datetime
from html.parser import HTMLParser
import uuid

from app import Customer, Order, Organization, User, app, db, default_organization_id
from auth_helpers import csrf_token, login_admin


class TableRowParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.rows = []
        self.row = None
        self.cell = None

    def handle_starttag(self, tag, attrs):
        if tag == 'tr':
            self.row = []
        elif tag == 'td' and self.row is not None:
            self.cell = []

    def handle_endtag(self, tag):
        if tag == 'td' and self.row is not None and self.cell is not None:
            self.row.append(' '.join(''.join(self.cell).split()))
            self.cell = None
        elif tag == 'tr' and self.row is not None:
            self.rows.append(self.row)
            self.row = None

    def handle_data(self, data):
        if self.cell is not None:
            self.cell.append(data)


def test_customer_table_cells_follow_their_column_headers():
    suffix = uuid.uuid4().hex[:12]
    page_name = f'Table Page {suffix}'
    phone = f'0900{suffix[:7]}'
    client = login_admin(app.test_client())

    with app.app_context():
        admin = User.query.filter_by(username='test_admin').first()
        organization_id = (
            admin.organization_id if admin and admin.organization_id
            else default_organization_id()
        )
        sales = User(
            username=f'table_sales_{suffix}',
            full_name=f'Table Sales {suffix}',
            password_hash='unused',
            role='sales',
            organization_id=organization_id,
        )
        db.session.add(sales)
        db.session.flush()
        customer = Customer(
            name=f'Table Layout {suffix}',
            organization_id=organization_id,
            page_name=page_name,
            assigned_user_id=sales.id,
            phone=phone,
            message_count=987654,
            last_message_date=datetime(2026, 1, 2, 3, 4),
            source='facebook',
            points=74,
        )
        db.session.add(customer)
        db.session.commit()
        customer_id = customer.id
        sales_id = sales.id

    try:
        response = client.get('/customers')
        assert response.status_code == 200
        page = response.get_data(as_text=True)
        parser = TableRowParser()
        parser.feed(page)
        row = next(
            row for row in parser.rows
            if len(row) == 12 and phone in row[6]
        )

        assert page.count('<col style="width:') == 12
        assert 'min-width: 1796px' in page
        assert 'Sales phụ trách' in page
        assert page_name in row[4]
        assert f'Table Sales {suffix}' in row[5]
        assert phone in row[6]
        assert '987654' in row[7]
        assert '02/01/2026' in row[8]
        assert 'Facebook' in row[9]
        assert '74' in row[10]
    finally:
        with app.app_context():
            customer = db.session.get(Customer, customer_id)
            if customer:
                db.session.delete(customer)
            sales = db.session.get(User, sales_id)
            if sales:
                db.session.delete(sales)
            db.session.commit()


def test_bulk_customer_assignment_updates_selected_customers_only():
    suffix = uuid.uuid4().hex
    client = login_admin(app.test_client())

    with app.app_context():
        admin = User.query.filter_by(username='test_admin').one()
        sales = User(
            username=f'bulk_sales_{suffix}',
            password_hash='unused',
            role='sales',
            organization_id=admin.organization_id,
        )
        selected = [
            Customer(name=f'Bulk selected {suffix} {index}', organization_id=admin.organization_id)
            for index in range(2)
        ]
        untouched = Customer(name=f'Bulk untouched {suffix}', organization_id=admin.organization_id)
        db.session.add_all([sales, *selected, untouched])
        db.session.flush()
        selected_ids = [customer.id for customer in selected]
        untouched_id = untouched.id
        sales_id = sales.id
        db.session.commit()

    try:
        response = client.post(
            '/customers/assign-bulk',
            data={
                'customer_ids': [str(customer_id) for customer_id in selected_ids],
                'assigned_user_id': str(sales_id),
                '_csrf_token': csrf_token(client, '/customers'),
            },
        )
        assert response.status_code == 302
        with app.app_context():
            assert all(
                db.session.get(Customer, customer_id).assigned_user_id == sales_id
                for customer_id in selected_ids
            )
            assert db.session.get(Customer, untouched_id).assigned_user_id is None
    finally:
        with app.app_context():
            for customer_id in selected_ids + [untouched_id]:
                customer = db.session.get(Customer, customer_id)
                if customer:
                    db.session.delete(customer)
            sales = db.session.get(User, sales_id)
            if sales:
                db.session.delete(sales)
            db.session.commit()


def test_bulk_customer_assignment_rejects_out_of_scope_customer_ids():
    suffix = uuid.uuid4().hex
    client = login_admin(app.test_client())

    with app.app_context():
        admin = User.query.filter_by(username='test_admin').one()
        foreign_org = Organization(
            name=f'Bulk foreign org {suffix}',
            slug=f'bulk-foreign-{suffix}',
        )
        db.session.add(foreign_org)
        db.session.flush()
        own_customer = Customer(
            name=f'Bulk own {suffix}',
            organization_id=admin.organization_id,
        )
        foreign_customer = Customer(
            name=f'Bulk foreign {suffix}',
            organization_id=foreign_org.id,
        )
        db.session.add_all([own_customer, foreign_customer])
        db.session.commit()
        own_customer_id = own_customer.id
        foreign_customer_id = foreign_customer.id
        foreign_org_id = foreign_org.id

    try:
        response = client.post(
            '/customers/assign-bulk',
            data={
                'customer_ids': [str(own_customer_id), str(foreign_customer_id)],
                'assigned_user_id': '',
                '_csrf_token': csrf_token(client, '/customers'),
            },
        )
        assert response.status_code == 302
        with app.app_context():
            assert db.session.get(Customer, own_customer_id).assigned_user_id is None
    finally:
        with app.app_context():
            for customer_id in (own_customer_id, foreign_customer_id):
                customer = db.session.get(Customer, customer_id)
                if customer:
                    db.session.delete(customer)
            foreign_org = db.session.get(Organization, foreign_org_id)
            if foreign_org:
                db.session.delete(foreign_org)
            db.session.commit()


def test_customer_search_matches_formatted_phone_and_associated_order_code():
    suffix = uuid.uuid4().hex[:12]
    name = f'Customer search {suffix}'
    order_code = f'LOOKUP-{suffix}'
    client = login_admin(app.test_client())

    with app.app_context():
        admin = User.query.filter_by(username='test_admin').one()
        customer = Customer(
            name=name,
            organization_id=admin.organization_id or default_organization_id(),
            phone='+84 (365) 173-904',
            source='manual',
        )
        db.session.add(customer)
        db.session.flush()
        order = Order(
            organization_id=customer.organization_id,
            customer_id=customer.id,
            code=order_code,
        )
        db.session.add(order)
        db.session.commit()
        customer_id, order_id = customer.id, order.id

    try:
        phone_result = client.get('/customers', query_string={'q': 'O365173904'})
        assert phone_result.status_code == 200
        assert name in phone_result.get_data(as_text=True)

        order_result = client.get('/customers', query_string={'q': order_code})
        assert order_result.status_code == 200
        assert name in order_result.get_data(as_text=True)
    finally:
        with app.app_context():
            order = db.session.get(Order, order_id)
            customer = db.session.get(Customer, customer_id)
            if order:
                db.session.delete(order)
            if customer:
                db.session.delete(customer)
            db.session.commit()
