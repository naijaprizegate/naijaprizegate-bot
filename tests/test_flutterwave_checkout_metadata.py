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