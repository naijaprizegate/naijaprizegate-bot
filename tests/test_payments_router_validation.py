import os

import pytest

# Use a temporary dummy database URL when importing the router.
# These tests do not connect to any database.
_previous_database_url = os.environ.get("DATABASE_URL")

os.environ["DATABASE_URL"] = (
    "postgresql+asyncpg://test:test@localhost:5432/test_db"
)

try:
    from routes.payments_router import _verified_amount_to_int
finally:
    if _previous_database_url is None:
        os.environ.pop("DATABASE_URL", None)
    else:
        os.environ["DATABASE_URL"] = _previous_database_url


@pytest.mark.parametrize(
    "raw_amount, expected",
    [
        ("40000", 40000),
        ("40000.00", 40000),
        (40000, 40000),
        (40000.0, 40000),
    ],
)
def test_verified_amount_accepts_whole_naira(raw_amount, expected):
    assert _verified_amount_to_int(
        {"amount": raw_amount}
    ) == expected


@pytest.mark.parametrize(
    "raw_amount",
    [
        None,
        "",
        "invalid",
        0,
        -100,
        "40000.50",
        True,
        "NaN",
        "Infinity",
    ],
)
def test_verified_amount_rejects_invalid_values(raw_amount):
    with pytest.raises(ValueError):
        _verified_amount_to_int(
            {"amount": raw_amount}
        )


def test_verified_amount_rejects_missing_amount():
    with pytest.raises(ValueError):
        _verified_amount_to_int({})