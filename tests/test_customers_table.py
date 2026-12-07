from datetime import datetime
from html.parser import HTMLParser
import uuid

from app import Customer, Order, User, app, db, default_organization_id
from auth_helpers import login_admin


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
        customer = Customer(
            name=f'Table Layout {suffix}',
            organization_id=organization_id,
            page_name=page_name,
            phone=phone,
            message_count=987654,
            last_message_date=datetime(2026, 1, 2, 3, 4),
            source='facebook',
            points=74,
        )
        db.session.add(customer)
        db.session.commit()
        customer_id = customer.id

    try:
        response = client.get('/customers')
        assert response.status_code == 200
        page = response.get_data(as_text=True)
        parser = TableRowParser()
        parser.feed(page)
        row = next(
            row for row in parser.rows
            if len(row) == 10 and phone in row[4]
        )

        assert page.count('<col style="width:') == 10
        assert 'min-width: 1600px' in page
        assert page_name in row[3]
        assert phone in row[4]
        assert '987654' in row[5]
        assert '02/01/2026' in row[6]
        assert 'Facebook' in row[7]
        assert '74' in row[8]
    finally:
        with app.app_context():
            customer = db.session.get(Customer, customer_id)
            if customer:
                db.session.delete(customer)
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
