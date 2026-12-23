from fastapi import HTTPException
from starlette.requests import Request

import pytest

from exampilot_app import telegram_webhook


def make_request(secret=None):
    headers = []
    if secret is not None:
        headers.append(
            (b"x-telegram-bot-api-secret-token", secret.encode("utf-8"))
        )

    return Request({
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "https",
        "path": "/telegram/webhook",
        "raw_path": b"/telegram/webhook",
        "query_string": b"",
        "headers": headers,
        "client": ("127.0.0.1", 12345),
        "server": ("testserver", 443),
    })


@pytest.mark.asyncio
async def test_webhook_accepts_correct_secret(monkeypatch):
    import exampilot_app

    monkeypatch.setattr(
        exampilot_app, "EXAMPILOT_WEBHOOK_SECRET", "test-secret-123"
    )
    monkeypatch.setattr(exampilot_app, "application", None)
    monkeypatch.setattr(exampilot_app, "BOT_READY", False)

    with pytest.raises(HTTPException) as exc_info:
        await telegram_webhook(make_request("test-secret-123"))

    assert exc_info.value.status_code == 503
    assert exc_info.value.detail == "ScholarGate bot is not ready"


@pytest.mark.asyncio
@pytest.mark.parametrize("supplied_secret", [None, "wrong-secret"])
async def test_webhook_rejects_missing_or_incorrect_secret(
    monkeypatch, supplied_secret
):
    import exampilot_app

    monkeypatch.setattr(
        exampilot_app, "EXAMPILOT_WEBHOOK_SECRET", "test-secret-123"
    )

    with pytest.raises(HTTPException) as exc_info:
        await telegram_webhook(make_request(supplied_secret))

    assert exc_info.value.status_code == 403
    assert exc_info.value.detail == "Invalid webhook secret"


def test_webhook_route_does_not_put_secret_in_url():
    import exampilot_app

    routes = [
        route.path
        for route in exampilot_app.app.routes
        if getattr(route, "path", "").startswith("/telegram/webhook")
    ]

    assert "/telegram/webhook" in routes
    assert "/telegram/webhook/{secret}" not in routes
