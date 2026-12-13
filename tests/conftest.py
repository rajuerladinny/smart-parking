from datetime import datetime, timedelta

import pytest

from smart_parking.config import (Config, FacilityConfig, PaymentConfig, PeakWindow, PricingConfig,
                                  SecurityConfig, VehicleRate)
from smart_parking.db import connect
from smart_parking.parking import ParkingService


@pytest.fixture
def cfg(tmp_path):
    return Config(
        database=":memory:",
        frames_dir=str(tmp_path / "frames"),
        facility=FacilityConfig(name="Test", capacity=3),
        pricing=PricingConfig(
            free_minutes=15, billing_unit_minutes=60,
            vehicle_types={"car": VehicleRate(40, 20, 300), "bike": VehicleRate(15, 10, 100)},
            peak_hours=[PeakWindow(days=["mon", "tue", "wed", "thu", "fri"], start="08:00", end="10:00", multiplier=1.5)],
            ev_discount_percent=20,
        ),
        payment=PaymentConfig(upi_vpa="test@upi", payee_name="Test Parking"),
        security=SecurityConfig(auth_database=":memory:"),
    )


@pytest.fixture
def svc(cfg):
    return ParkingService(connect(":memory:"), cfg)


# Monday 14 Dec 2026
MON = datetime(2026, 12, 14)


def at(h, m=0, day=0):
    return MON.replace(hour=h, minute=m) + timedelta(days=day)


@pytest.fixture(scope="session", autouse=True)
def _drop_test_schemas():
    """With SMART_PARKING_TEST_POSTGRES set, every ':memory:' database is a Postgres schema."""
    yield
    import os
    url = os.environ.get("SMART_PARKING_TEST_POSTGRES")
    if url:
        import psycopg
        with psycopg.connect(url, autocommit=True) as c:
            for (name,) in c.execute("SELECT nspname FROM pg_namespace WHERE nspname LIKE 't\\_%'").fetchall():
                c.execute(f'DROP SCHEMA "{name}" CASCADE')
