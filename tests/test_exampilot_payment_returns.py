import os
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest


_previous_database_url = os.environ.get("DATABASE_URL")
os.environ["DATABASE_URL"] = (
    "postgresql+asyncpg://test:test@localhost:5432/test_db"
)

try:
    from handlers import exampilot_core as core
finally:
    if _previous_database_url is None:
        os.environ.pop("DATABASE_URL", None)
    else:
        os.environ["DATABASE_URL"] = _previous_database_url


def make_update():
    message = SimpleNamespace(reply_text=AsyncMock())
    user = SimpleNamespace(id=12345, first_name="Test")
    update = SimpleNamespace(
        effective_user=user,
        effective_message=message,
    )
    context = SimpleNamespace(user_data={})
    return update, context, message


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload, handler_name",
    [
        ("payok_mockjamb_REF123", "mockjamb_payment_success_handler"),
        ("payok_mockwaec_REF123", "mockwaec_payment_success_handler"),
    ],
)
async def test_mock_payment_returns_use_existing_success_handlers(
    monkeypatch, payload, handler_name
):
    update, context, _ = make_update()
    handler = AsyncMock()
    monkeypatch.setattr(core, handler_name, handler)

    handled = await core._handle_payment_return(
        update, context, payload
    )

    assert handled is True
    handler.assert_awaited_once_with(
        update, context, "REF123"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload, getter_name, screen_name, payment",
    [
        (
            "payok_jamb_REF123",
            "get_jamb_payment",
            "send_jamb_topic_access_screen",
            {"subject_code": "ENG", "topic_id": "TOPIC1"},
        ),
        (
            "payok_waec_REF123",
            "get_waec_payment",
            "send_waec_topic_access_screen",
            {"subject_code": "ENG", "topic_id": "TOPIC1"},
        ),
    ],
)
async def test_topic_payment_returns_verify_and_open_access_screen(
    monkeypatch, payload, getter_name, screen_name, payment
):
    update, context, message = make_update()
    verify = AsyncMock(return_value=(payment, None))
    screen = AsyncMock()

    monkeypatch.setattr(core, "_get_verified_payment", verify)
    monkeypatch.setattr(core, screen_name, screen)

    handled = await core._handle_payment_return(
        update, context, payload
    )

    assert handled is True
    verify.assert_awaited_once()
    screen.assert_awaited_once_with(
        message, context, "ENG", "TOPIC1", 12345
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload, screen_name, payment",
    [
        (
            "payok_jambmocksubject_REF123",
            "open_jamb_subject_mock_screen",
            {"subject_code": "ENG"},
        ),
        (
            "payok_waecmocksubject_REF123",
            "open_waec_subject_mock_screen",
            {"subject_code": "ENG"},
        ),
    ],
)
async def test_subject_mock_returns_use_subject_from_payment_record(
    monkeypatch, payload, screen_name, payment
):
    update, context, _ = make_update()
    monkeypatch.setattr(
        core,
        "_get_verified_payment",
        AsyncMock(return_value=(payment, None)),
    )
    screen = AsyncMock()
    monkeypatch.setattr(core, screen_name, screen)

    handled = await core._handle_payment_return(
        update, context, payload
    )

    assert handled is True
    screen.assert_awaited_once_with(update, context, "ENG")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload",
    [
        "payok_university_REF123",
        "payok_universitymockcourse_REF123",
    ],
)
async def test_university_payment_return_opens_university_menu(
    monkeypatch, payload
):
    update, context, message = make_update()
    monkeypatch.setattr(
        core,
        "_get_verified_payment",
        AsyncMock(return_value=({"payment_status": "successful"}, None)),
    )
    university = AsyncMock()
    monkeypatch.setattr(core, "university_handler", university)

    handled = await core._handle_payment_return(
        update, context, payload
    )

    assert handled is True
    message.reply_text.assert_awaited_once()
    university.assert_awaited_once_with(update, context)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reason",
    ["not_found", "not_confirmed", "wrong_user"],
)
async def test_unverified_jamb_payment_is_rejected(
    monkeypatch, reason
):
    update, context, message = make_update()
    monkeypatch.setattr(
        core,
        "_get_verified_payment",
        AsyncMock(return_value=(None, reason)),
    )

    handled = await core._handle_payment_return(
        update, context, "payok_jamb_REF123"
    )

    assert handled is True
    message.reply_text.assert_awaited_once()


@pytest.mark.asyncio
async def test_payment_failure_return_does_not_claim_definitive_decline():
    update, context, message = make_update()

    handled = await core._handle_payment_return(
        update, context, "payfail_jamb_REF123"
    )

    assert handled is True
    message.reply_text.assert_awaited_once()
    text = message.reply_text.await_args.args[0]
    assert "has not been confirmed" in text


@pytest.mark.asyncio
async def test_unknown_payload_is_not_handled():
    update, context, _ = make_update()

    handled = await core._handle_payment_return(
        update, context, "unknown_payload"
    )

    assert handled is False
