from conftest import at

from smart_parking.pricing import calculate_fee


def test_free_period(cfg):
    assert calculate_fee(cfg.pricing, at(12), at(12, 15)).total == 0


def test_minimum_and_rounding(cfg):
    fb = calculate_fee(cfg.pricing, at(12), at(12, 16))
    assert fb.units == 1 and fb.total == 40


def test_peak_hours(cfg):
    # 08:00 and 09:00 units are peak (x1.5), 10:00 is not
    fb = calculate_fee(cfg.pricing, at(8), at(10, 30))
    assert fb.units == 3
    assert fb.base == 120 and fb.peak_surcharge == 40 and fb.total == 160


def test_weekend_has_no_weekday_peak(cfg):
    sat = at(8, day=-2)  # Saturday 12 Dec
    assert calculate_fee(cfg.pricing, sat, sat.replace(hour=10)).total == 80


def test_vehicle_type_rate(cfg):
    assert calculate_fee(cfg.pricing, at(12), at(14), "bike").total == 30


def test_daily_cap(cfg):
    fb = calculate_fee(cfg.pricing, at(0), at(0, day=2))  # 48h
    assert fb.total == 600 and fb.cap_savings > 0


def test_ev_discount_and_prepaid(cfg):
    fb = calculate_fee(cfg.pricing, at(12), at(14), is_ev=True)
    assert fb.total == 64  # 80 - 20%
    fb = calculate_fee(cfg.pricing, at(12), at(15), prepaid=80)
    assert fb.total == 40 and fb.prepaid_credit == 80


def test_pass_holder_free(cfg):
    assert calculate_fee(cfg.pricing, at(8), at(20), pass_holder=True).total == 0
