from types import SimpleNamespace

import pytest

from app import (
    OrderItem,
    calculate_order_commission_breakdown,
    calculate_order_total,
    parse_commission_amount,
    parse_vnd_amount,
)


def test_order_totals_use_decimal_arithmetic_and_round_half_up():
    item = OrderItem(quantity=0.1, unit_price=35)

    assert calculate_order_total([item], discount_amount=0, vat_amount=0) == 4


def test_commission_calculation_and_imported_prices_round_half_up():
    order = SimpleNamespace(
        items=[SimpleNamespace(
            id=1,
            quantity=1,
            unit_price=3,
            cost_price_snapshot=0.5,
            unit='cái',
        )],
        discount_amount=0,
    )

    assert calculate_order_commission_breakdown(order)['commission'] == 3
    assert parse_commission_amount('2,5') == 3


@pytest.mark.parametrize(
    ('value', 'expected'),
    [('2.49', 2), ('2.5', 3), ('2.51', 3)],
)
def test_vnd_amounts_round_to_whole_dong_half_up(value, expected):
    assert parse_vnd_amount(value, 'Số tiền') == expected


@pytest.mark.parametrize('value', ['NaN', 'Infinity', '-1', True])
def test_vnd_amounts_reject_negative_non_finite_and_boolean_values(value):
    with pytest.raises(ValueError):
        parse_vnd_amount(value, 'Số tiền')


def test_vnd_amounts_reject_values_above_exact_storage_limit():
    with pytest.raises(ValueError, match='giới hạn'):
        parse_vnd_amount('9007199254740992', 'Số tiền')

    item = OrderItem(quantity=2, unit_price=9007199254740991)
    with pytest.raises(ValueError, match='giới hạn'):
        calculate_order_total([item], discount_amount=0, vat_amount=0)
