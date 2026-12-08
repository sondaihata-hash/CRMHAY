from datetime import datetime, timedelta
import uuid

from app import Customer, Reminder, User, app, db, default_organization_id
from auth_helpers import login_admin


def test_reminder_filters_include_overdue_status_and_keep_other_items_separate():
    suffix = uuid.uuid4().hex
    client = login_admin(app.test_client())

    with app.app_context():
        admin = User.query.filter_by(username='test_admin').one()
        organization_id = admin.organization_id or default_organization_id()
        customer = Customer(
            name=f'Reminder filter customer {suffix}',
            organization_id=organization_id,
        )
        db.session.add(customer)
        db.session.flush()
        now = datetime.utcnow()
        reminders = [
            Reminder(
                organization_id=organization_id,
                customer_id=customer.id,
                title=f'Overdue reminder {suffix}',
                due_at=now - timedelta(hours=1),
            ),
            Reminder(
                organization_id=organization_id,
                customer_id=customer.id,
                title=f'Upcoming reminder {suffix}',
                due_at=now + timedelta(hours=1),
            ),
            Reminder(
                organization_id=organization_id,
                customer_id=customer.id,
                title=f'Completed reminder {suffix}',
                status='done',
                due_at=now - timedelta(days=1),
            ),
            Reminder(
                organization_id=organization_id,
                customer_id=customer.id,
                title=f'No due date reminder {suffix}',
                due_at=None,
            ),
        ]
        db.session.add_all(reminders)
        db.session.commit()
        customer_id = customer.id
        reminder_ids = [reminder.id for reminder in reminders]

    try:
        overdue_response = client.get('/reminders?filter=overdue')
        assert overdue_response.status_code == 200
        overdue_page = overdue_response.get_data(as_text=True)
        assert f'Overdue reminder {suffix}' in overdue_page
        assert f'Upcoming reminder {suffix}' not in overdue_page
        assert f'Completed reminder {suffix}' not in overdue_page
        assert f'No due date reminder {suffix}' not in overdue_page
        assert overdue_page.count('Quá hạn') >= 2

        pending_response = client.get('/reminders?filter=pending')
        pending_page = pending_response.get_data(as_text=True)
        assert f'Overdue reminder {suffix}' in pending_page
        assert f'Upcoming reminder {suffix}' in pending_page
        assert f'No due date reminder {suffix}' in pending_page
        assert f'Completed reminder {suffix}' not in pending_page

        done_response = client.get('/reminders?filter=done')
        done_page = done_response.get_data(as_text=True)
        assert f'Completed reminder {suffix}' in done_page
        assert f'Overdue reminder {suffix}' not in done_page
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


def test_reminder_list_is_paginated_and_preserves_filter_on_next_page():
    suffix = uuid.uuid4().hex
    client = login_admin(app.test_client())

    with app.app_context():
        admin = User.query.filter_by(username='test_admin').one()
        organization_id = admin.organization_id or default_organization_id()
        customer = Customer(
            name=f'Reminder page customer {suffix}',
            organization_id=organization_id,
        )
        db.session.add(customer)
        db.session.flush()
        start = datetime.utcnow()
        reminders = [
            Reminder(
                organization_id=organization_id,
                customer_id=customer.id,
                title=f'Paged reminder {suffix} {index}',
                due_at=start + timedelta(days=index + 1),
            )
            for index in range(51)
        ]
        db.session.add_all(reminders)
        db.session.commit()
        customer_id = customer.id
        reminder_ids = [reminder.id for reminder in reminders]

    try:
        first_page = client.get('/reminders?filter=pending&page=1')
        assert first_page.status_code == 200
        first_html = first_page.get_data(as_text=True)
        assert 'Trang 1 /' in first_html
        assert 'href="/reminders?page=2&amp;filter=pending"' in first_html

        second_page = client.get('/reminders?filter=pending&page=2')
        assert second_page.status_code == 200
        second_html = second_page.get_data(as_text=True)
        assert 'Trang 2 /' in second_html
        assert any(
            f'Paged reminder {suffix} {index}' in second_html
            for index in range(51)
        )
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
