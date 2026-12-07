import pytest
from sqlalchemy import inspect, text

from app import app, db, ensure_sales_product_cost_schema
from auth_helpers import login_admin


def _create_legacy_cost_table():
    db.session.execute(text('DROP TABLE sales_product_cost'))
    db.session.execute(text(
        'CREATE TABLE sales_product_cost ('
        'id INTEGER PRIMARY KEY, '
        'organization_id INTEGER NOT NULL, '
        'sales_user_id INTEGER NOT NULL, '
        'product_code VARCHAR(100) NOT NULL, '
        'product_name VARCHAR(300), '
        'cost_price FLOAT NOT NULL, '
        'updated_by_user_id INTEGER, '
        'updated_at TIMESTAMP NOT NULL)'
    ))
    db.session.commit()


def test_settings_page_migrates_empty_legacy_cost_table():
    with app.app_context():
        _create_legacy_cost_table()
        ensure_sales_product_cost_schema()
        columns = {
            column['name']
            for column in inspect(db.engine).get_columns('sales_product_cost')
        }
        assert {'employee_code', 'unit'}.issubset(columns)

    client = login_admin(app.test_client())
    response = client.get('/settings')
    assert response.status_code == 200
    assert 'Bảng giá vốn Google Sheets' in response.get_data(as_text=True)


def test_legacy_cost_migration_preserves_nonempty_table():
    with app.app_context():
        _create_legacy_cost_table()
        db.session.execute(text(
            "INSERT INTO sales_product_cost "
            "(organization_id, sales_user_id, product_code, cost_price, updated_at) "
            "VALUES (1, 1, 'SKU-LEGACY', 10, CURRENT_TIMESTAMP)"
        ))
        db.session.commit()

        with pytest.raises(RuntimeError, match='legacy rows'):
            ensure_sales_product_cost_schema()

        assert db.session.execute(
            text('SELECT count(*) FROM sales_product_cost')
        ).scalar() == 1
        db.session.execute(text('DROP TABLE sales_product_cost'))
        db.session.commit()
        db.metadata.create_all(bind=db.engine, tables=[
            db.metadata.tables['sales_product_cost'],
        ])
