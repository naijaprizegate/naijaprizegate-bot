from services import flutterwave_client


class FakeResponse:
    def raise_for_status(self):
        pass

    def json(self):
        return {
            "status": "success",
            "data": {
                "link": "https://checkout.example.test/payment"
            },
        }


class FakeAsyncClient:
    def __init__(self, **kwargs):
        self.timeout = kwargs.get("timeout")

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def post(self, url, json, headers):
        self.payload = json
        self.headers = headers
        self.url = url

        captured_request.clear()
        captured_request.update({
            "url": url,
            "payload": json,
            "headers": headers,
        })

        return FakeResponse()


captured_request = {}


import pytest


@pytest.mark.asyncio
async def test_checkout_reserved_metadata_cannot_be_overridden(
    monkeypatch,
):
    captured_request.clear()

    monkeypatch.setattr(
        flutterwave_client,
        "FLW_SECRET_KEY",
        "test-secret-key",
    )

    monkeypatch.setattr(
        flutterwave_client.httpx,
        "AsyncClient",
        FakeAsyncClient,
    )

    checkout_url = (
        await flutterwave_client.create_flutterwave_checkout_link(
            tg_id=12345,
            amount=5000,
            username="testuser",
            email="test@example.com",
            tx_ref="NPG-TEST-001",
            product_type="JAMB",
            meta={
                "tg_id": "99999",
                "username": "anotheruser",
                "product_type": "TRIVIA",
                "subject_code": "ENG",
            },
        )
    )

    assert checkout_url == (
        "https://checkout.example.test/payment"
    )

    saved_meta = captured_request["payload"]["meta"]

    # Reserved fields must retain the original checkout values.
    assert saved_meta["tg_id"] == "12345"
    assert saved_meta["username"] == "testuser"
    assert saved_meta["product_type"] == "JAMB"

    # Additional metadata should still be preserved.
    assert saved_meta["subject_code"] == "ENG"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("product_type", "expected_title"),
    [
        ("TRIVIA", "NaijaPrizeGate"),
        ("JAMB", "ScholarGate"),
        ("WAEC", "ScholarGate"),
        ("MOCKJAMB", "ScholarGate"),
        ("MOCKWAEC", "ScholarGate"),
        ("JAMBMOCKSUBJECT", "ScholarGate"),
        ("WAECMOCKSUBJECT", "ScholarGate"),
        ("UNIVERSITY", "ScholarGate"),
        ("UNIVERSITYMOCKcourse", "ScholarGate"),
    ],
)
async def test_checkout_title_matches_product(
    monkeypatch,
    product_type,
    expected_title,
):
    captured_request.clear()

    monkeypatch.setattr(
        flutterwave_client,
        "FLW_SECRET_KEY",
        "test-secret-key",
    )

    monkeypatch.setattr(
        flutterwave_client.httpx,
        "AsyncClient",
        FakeAsyncClient,
    )

    await flutterwave_client.create_flutterwave_checkout_link(
        tg_id=12345,
        amount=5000,
        username="testuser",
        email="test@example.com",
        tx_ref=f"TEST-{product_type}",
        product_type=product_type,
    )

    actual_title = captured_request["payload"]["customizations"]["title"]

    assert actual_title == expected_title


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("product_type", "amount", "expected_valid"),
    [
        ("JAMB", 100, True),
        ("JAMB", 200, True),
        ("JAMB", 300, True),
        ("JAMB", 400, True),
        ("JAMB", 500, False),
        ("WAEC", 100, True),
        ("WAEC", 200, True),
        ("WAEC", 300, True),
        ("WAEC", 400, True),
        ("WAEC", 500, False),
        ("UNIVERSITY", 100, True),
        ("UNIVERSITY", 200, True),
        ("UNIVERSITY", 300, True),
        ("UNIVERSITY", 400, True),
        ("UNIVERSITY", 500, False),
        ("UNIVERSITYMOCKcourse", 100, True),
        ("UNIVERSITYMOCKcourse", 200, True),
        ("UNIVERSITYMOCKcourse", 300, True),
        ("UNIVERSITYMOCKcourse", 400, True),
        ("UNIVERSITYMOCKcourse", 500, True),
        ("UNIVERSITYMOCKcourse", 600, False),
    ],
)
async def test_create_checkout_validates_university_packages(
    monkeypatch,
    product_type,
    amount,
    expected_valid,
):
    monkeypatch.setattr(
        flutterwave_client,
        "FLW_SECRET_KEY",
        "test-secret-key",
    )
    monkeypatch.setattr(
        flutterwave_client,
        "WEBHOOK_REDIRECT_URL",
        "https://example.test/return",
    )

    captured = {}

    async def fake_create_flutterwave_checkout_link(**kwargs):
        captured.update(kwargs)
        return "https://checkout.example.test/payment"

    monkeypatch.setattr(
        flutterwave_client,
        "create_flutterwave_checkout_link",
        fake_create_flutterwave_checkout_link,
    )

    result = await flutterwave_client.create_checkout(
        user_id=12345,
        amount=amount,
        product_type=product_type,
    )

    if expected_valid:
        assert result == "https://checkout.example.test/payment"
        assert captured["product_type"] == product_type.upper().strip()
        assert captured["amount"] == amount
    else:
        assert result is None
        assert captured == {}
