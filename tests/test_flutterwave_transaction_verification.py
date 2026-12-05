from decimal import Decimal

import pytest

from services import flutterwave_client


def install_fake_flutterwave_response(monkeypatch, payload):
    """
    Simulate Flutterwave's API without making a real HTTP request.
    """

    calls = []

    class FakeResponse:
        def raise_for_status(self):
            pass

        def json(self):
            return payload

    class FakeAsyncClient:
        def __init__(self, timeout=None):
            self.timeout = timeout

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def get(self, url, params=None, headers=None):
            calls.append({
                "url": url,
                "params": params,
                "headers": headers,
            })
            return FakeResponse()

    monkeypatch.setattr(
        flutterwave_client.httpx,
        "AsyncClient",
        FakeAsyncClient,
    )

    monkeypatch.setattr(
        flutterwave_client,
        "FLW_SECRET_KEY",
        "test-secret-key",
    )

    return calls


@pytest.mark.asyncio
async def test_verify_payment_returns_verified_transaction_details(
    monkeypatch,
):
    payload = {
        "status": "success",
        "message": "Transaction fetched successfully",
        "data": {
            "id": 123456,
            "tx_ref": "NPG-TEST-001",
            "amount": "40000.50",
            "currency": "NGN",
            "status": "successful",
            "meta": {
                "product_type": "JAMB",
            },
        },
    }

    calls = install_fake_flutterwave_response(
        monkeypatch,
        payload,
    )

    result = await flutterwave_client.verify_payment(
        "NPG-TEST-001"
    )

    assert result["status"] == "successful"
    assert result["tx_ref"] == "NPG-TEST-001"
    assert result["flw_tx_id"] == 123456
    assert result["amount"] == Decimal("40000.50")
    assert result["currency"] == "NGN"
    assert result["meta"]["product_type"] == "JAMB"

    assert len(calls) == 1
    assert calls[0]["url"].endswith(
        "/transactions/verify_by_reference"
    )
    assert calls[0]["params"] == {
        "tx_ref": "NPG-TEST-001"
    }
    assert calls[0]["headers"]["Authorization"] == (
        "Bearer test-secret-key"
    )


@pytest.mark.asyncio
async def test_verify_payment_rejects_reference_mismatch(monkeypatch):
    payload = {
        "status": "success",
        "data": {
            "id": 123456,
            "tx_ref": "NPG-DIFFERENT-002",
            "amount": 1000,
            "currency": "NGN",
            "status": "successful",
        },
    }

    install_fake_flutterwave_response(
        monkeypatch,
        payload,
    )

    result = await flutterwave_client.verify_payment(
        "NPG-TEST-002"
    )

    assert result["status"] == "invalid"
    assert result["requested_tx_ref"] == "NPG-TEST-002"
    assert result["tx_ref"] == "NPG-DIFFERENT-002"


@pytest.mark.asyncio
async def test_verify_payment_rejects_missing_currency(monkeypatch):
    payload = {
        "status": "success",
        "data": {
            "id": 123457,
            "tx_ref": "NPG-TEST-003",
            "amount": 1000,
            "status": "successful",
        },
    }

    install_fake_flutterwave_response(
        monkeypatch,
        payload,
    )

    result = await flutterwave_client.verify_payment(
        "NPG-TEST-003"
    )

    assert result["status"] == "invalid"
    assert result["error"] == (
        "Missing Flutterwave transaction currency"
    )


@pytest.mark.asyncio
async def test_verify_payment_rejects_invalid_amount(monkeypatch):
    payload = {
        "status": "success",
        "data": {
            "id": 123458,
            "tx_ref": "NPG-TEST-004",
            "amount": "invalid-amount",
            "currency": "NGN",
            "status": "successful",
        },
    }

    install_fake_flutterwave_response(
        monkeypatch,
        payload,
    )

    result = await flutterwave_client.verify_payment(
        "NPG-TEST-004"
    )

    assert result["status"] == "invalid"
    assert result["error"] == (
        "Invalid Flutterwave transaction amount"
    )


@pytest.mark.asyncio
async def test_verify_payment_preserves_pending_status(monkeypatch):
    payload = {
        "status": "success",
        "data": {
            "id": 123459,
            "tx_ref": "NPG-TEST-005",
            "amount": 1000,
            "currency": "NGN",
            "status": "pending",
        },
    }

    install_fake_flutterwave_response(
        monkeypatch,
        payload,
    )

    result = await flutterwave_client.verify_payment(
        "NPG-TEST-005"
    )

    assert result["status"] == "pending"
    assert result["tx_ref"] == "NPG-TEST-005"


@pytest.mark.asyncio
async def test_verify_payment_handles_flutterwave_api_failure(monkeypatch):
    payload = {
        "status": "error",
        "message": "Unable to verify transaction",
    }

    install_fake_flutterwave_response(
        monkeypatch,
        payload,
    )

    result = await flutterwave_client.verify_payment(
        "NPG-TEST-006"
    )

    assert result["status"] == "error"
    assert result["tx_ref"] == "NPG-TEST-006"