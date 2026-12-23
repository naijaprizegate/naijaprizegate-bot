import os

import pytest

# Use a temporary dummy database URL when importing the router.
# These tests do not connect to any database.
_previous_database_url = os.environ.get("DATABASE_URL")

os.environ["DATABASE_URL"] = (
    "postgresql+asyncpg://test:test@localhost:5432/test_db"
)

try:
    from routes import payments_router as router
    _verified_amount_to_int = router._verified_amount_to_int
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


@pytest.mark.parametrize(
    "tx_ref, expected",
    [
        ("UNIVERSITYMOCKCOURSE-ABC123", "UNIVERSITYMOCKCOURSE"),
        ("WAECMOCKSUBJECT-ABC123", "WAECMOCKSUBJECT"),
        ("JAMBMOCKSUBJECT-ABC123", "JAMBMOCKSUBJECT"),
        ("UNIVERSITY-ABC123", "UNIVERSITY"),
        ("JAMB-ABC123", "JAMB"),
        ("WAEC-ABC123", "WAEC"),
        ("MOCKJAMBROOMFRIEND-ABC123", "MOCKJAMB"),
        ("MOCKJAMBROOM-ABC123", "MOCKJAMB"),
        ("MOCKWAECROOMFRIEND-ABC123", "MOCKWAEC"),
        ("MOCKWAECFRIENDS-ABC123", "MOCKWAEC"),
        ("MOCKJAMB-ABC123", "MOCKJAMB"),
        ("MOCKWAEC-ABC123", "MOCKWAEC"),
        ("TRIVIA-ABC123", "TRIVIA"),
    ],
)
def test_product_type_from_transaction_reference(tx_ref, expected):
    assert router._product_type_from_tx_ref(tx_ref) == expected


@pytest.mark.parametrize(
    "product_type, expected_payload",
    [
        ("JAMB", "payok_jamb"),
        ("WAEC", "payok_waec"),
        ("JAMBMOCKSUBJECT", "payok_jambmocksubject"),
        ("WAECMOCKSUBJECT", "payok_waecmocksubject"),
        ("MOCKJAMB", "payok_mockjamb"),
        ("MOCKWAEC", "payok_mockwaec"),
        ("UNIVERSITY", "payok_university"),
        ("UNIVERSITYMOCKCOURSE", "payok_universitymockcourse"),
    ],
)
def test_education_success_urls_return_to_exampilot(
    monkeypatch, product_type, expected_payload
):
    monkeypatch.setenv("EXAMPILOT_BOT_USERNAME", "ScholarGateTestBot")

    url = router._success_url("REF123", product_type)

    assert url == (
        f"https://t.me/ScholarGateTestBot?start={expected_payload}_REF123"
    )


@pytest.mark.parametrize(
    "product_type, expected_payload",
    [
        ("JAMB", "payfail_jamb"),
        ("WAEC", "payfail_waec"),
        ("JAMBMOCKSUBJECT", "payfail_jambmocksubject"),
        ("WAECMOCKSUBJECT", "payfail_waecmocksubject"),
        ("MOCKJAMB", "payfail_mockjamb"),
        ("MOCKWAEC", "payfail_mockwaec"),
        ("UNIVERSITY", "payfail_university"),
        ("UNIVERSITYMOCKCOURSE", "payfail_universitymockcourse"),
    ],
)
def test_education_failure_urls_return_to_exampilot(
    monkeypatch, product_type, expected_payload
):
    monkeypatch.setenv("EXAMPILOT_BOT_USERNAME", "ScholarGateTestBot")

    url = router._failed_url("REF123", product_type)

    assert url == (
        f"https://t.me/ScholarGateTestBot?start={expected_payload}_REF123"
    )


def test_trivia_success_url_still_returns_to_naijaprizegate(monkeypatch):
    monkeypatch.setattr(router, "BOT_USERNAME", "NaijaPrizeGateBot")

    assert router._success_url("REF123", "TRIVIA") == (
        "https://t.me/NaijaPrizeGateBot?start=payok_trivia_REF123"
    )


def test_trivia_failure_url_still_returns_to_naijaprizegate(monkeypatch):
    monkeypatch.setattr(router, "BOT_USERNAME", "NaijaPrizeGateBot")

    assert router._failed_url("REF123", "TRIVIA") == (
        "https://t.me/NaijaPrizeGateBot?start=payfail_trivia_REF123"
    )


def test_education_urls_are_unavailable_without_exampilot_username(monkeypatch):
    monkeypatch.delenv("EXAMPILOT_BOT_USERNAME", raising=False)

    assert router._success_url("REF123", "JAMB") is None
    assert router._failed_url("REF123", "JAMB") is None


def test_unknown_product_has_no_payment_return_url(monkeypatch):
    monkeypatch.setenv("EXAMPILOT_BOT_USERNAME", "ScholarGateTestBot")

    assert router._success_url("REF123", "UNKNOWN") is None
    assert router._failed_url("REF123", "UNKNOWN") is None

@pytest.mark.parametrize(
    "product_type, subject_code, success_payload, failure_payload",
    [
        (
            "JAMBMOCKSUBJECT",
            "English",
            "payok_jambmocksubject_english_REF123",
            "payfail_jambmocksubject_english_REF123",
        ),
        (
            "WAECMOCKSUBJECT",
            "Biology",
            "payok_waecmocksubject_biology_REF123",
            "payfail_waecmocksubject_biology_REF123",
        ),
    ],
)
def test_subject_mock_urls_preserve_subject_code(
    monkeypatch,
    product_type,
    subject_code,
    success_payload,
    failure_payload,
):
    monkeypatch.setenv("EXAMPILOT_BOT_USERNAME", "ScholarGateTestBot")

    assert router._success_url("REF123", product_type, subject_code) == (
        f"https://t.me/ScholarGateTestBot?start={success_payload}"
    )
    assert router._failed_url("REF123", product_type, subject_code) == (
        f"https://t.me/ScholarGateTestBot?start={failure_payload}"
    )


@pytest.mark.parametrize(
    "outcome, expected_text",
    [
        ("success", "Payment successful"),
        ("failed", "Payment was not successful"),
        ("verified_pending", "Your payment was confirmed"),
        ("unknown", "We could not confirm your payment status"),
    ],
)
def test_telegram_return_html_has_accurate_missing_url_message(
    outcome, expected_text
):
    result = router._telegram_return_html(None, "ScholarGate", outcome=outcome)

    assert expected_text in result
    assert "Payment processed" not in result


def test_verified_pending_message_warns_customer_not_to_pay_again():
    result = router._telegram_return_html(
        None, "ScholarGate", outcome="verified_pending"
    )

    assert "Do not pay again" in result


def test_telegram_return_link_escapes_html_attribute_values():
    result = router._telegram_return_link(
        'https://t.me/ScholarGate?start=test&next="unsafe"',
        "ScholarGate",
    )

    assert "&amp;" in result
    assert "&quot;" in result
    assert 'href="https://t.me/ScholarGate?start=test&next="unsafe""' not in result


def test_telegram_bot_home_url_does_not_include_payment_payload(monkeypatch):
    monkeypatch.setenv("EXAMPILOT_BOT_USERNAME", "ScholarGateTestBot")
    monkeypatch.setattr(router, "BOT_USERNAME", "NaijaPrizeGateBot")

    assert router._telegram_bot_home_url("JAMB") == (
        "https://t.me/ScholarGateTestBot"
    )
    assert router._telegram_bot_home_url("TRIVIA") == (
        "https://t.me/NaijaPrizeGateBot"
    )

@pytest.mark.asyncio
async def test_university_finalization_accepts_matching_stored_amount(monkeypatch):
    payment = {
        "amount_paid": "40000",
        "user_id": 12345,
        "question_credits_added": 500,
        "mock_sessions_added": 0,
    }
    finalize_calls = {}

    async def fake_get_payment(session, tx_ref):
        return payment

    async def fake_finalize(session, **kwargs):
        finalize_calls.update(kwargs)
        return True, {"payment_reference": "UNIVERSITY-REF123"}, 500, 0

    monkeypatch.setattr(
        router, "get_university_payment", fake_get_payment
    )
    monkeypatch.setattr(
        router, "finalize_university_payment", fake_finalize
    )

    product_type, info = await router._finalize_from_verified_data(
        object(),
        tx_ref="UNIVERSITY-REF123",
        verified={"amount": "40000"},
    )

    assert product_type == "UNIVERSITY"
    assert info["status"] == "successful"
    assert info["credited_now"] is True
    assert finalize_calls["user_id"] == 12345
    assert finalize_calls["amount_paid"] == 40000


@pytest.mark.asyncio
async def test_university_amount_mismatch_blocks_finalization(monkeypatch):
    payment = {
        "amount_paid": "39000",
        "user_id": 12345,
        "question_credits_added": 500,
        "mock_sessions_added": 0,
    }
    finalize_called = False

    async def fake_get_payment(session, tx_ref):
        return payment

    async def fake_finalize(session, **kwargs):
        nonlocal finalize_called
        finalize_called = True
        return True, {"payment_reference": tx_ref}, 500, 0

    monkeypatch.setattr(
        router, "get_university_payment", fake_get_payment
    )
    monkeypatch.setattr(
        router, "finalize_university_payment", fake_finalize
    )

    product_type, info = await router._finalize_from_verified_data(
        object(),
        tx_ref="UNIVERSITY-REF123",
        verified={"amount": "40000"},
    )

    assert product_type == "UNIVERSITY"
    assert info["status"] == "error"
    assert info["reason"] == "university_amount_mismatch"
    assert info["credited_now"] is False
    assert finalize_called is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stored_amount",
    [None, True, "", "invalid", 0, -100, "40000.50", "NaN", "Infinity"],
)
async def test_university_invalid_stored_amount_blocks_finalization(
    monkeypatch, stored_amount
):
    payment = {
        "amount_paid": stored_amount,
        "user_id": 12345,
        "question_credits_added": 500,
        "mock_sessions_added": 0,
    }
    finalize_called = False

    async def fake_get_payment(session, tx_ref):
        return payment

    async def fake_finalize(session, **kwargs):
        nonlocal finalize_called
        finalize_called = True
        return True, {"payment_reference": "UNIVERSITY-REF123"}, 500, 0

    monkeypatch.setattr(
        router, "get_university_payment", fake_get_payment
    )
    monkeypatch.setattr(
        router, "finalize_university_payment", fake_finalize
    )

    product_type, info = await router._finalize_from_verified_data(
        object(),
        tx_ref="UNIVERSITY-REF123",
        verified={"amount": "40000"},
    )

    assert product_type == "UNIVERSITY"
    assert info["status"] == "error"
    assert info["credited_now"] is False
    assert finalize_called is False
    assert info["reason"] in {
        "missing_or_invalid_stored_amount",
        "invalid_stored_amount",
    }


class _RedirectTestSession:
    async def rollback(self):
        pass


@pytest.mark.asyncio
async def test_flutterwave_redirect_escapes_tx_ref_in_error_html(monkeypatch):
    tx_ref = "TRIVIA-<script>alert(1)</script>"

    async def fake_verify_payment(_tx_ref):
        raise RuntimeError("Simulated verification failure")

    monkeypatch.setattr(router, "verify_payment", fake_verify_payment)

    response = await router.flutterwave_redirect(
        tx_ref=tx_ref,
        session=_RedirectTestSession(),
    )

    body = response.body.decode("utf-8")

    assert response.status_code == 200
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in body
    assert "<script>alert(1)</script>" not in body


@pytest.mark.asyncio
async def test_flutterwave_redirect_status_escapes_tx_ref_in_error_html(monkeypatch):
    tx_ref = "TRIVIA-<script>alert(1)</script>"

    async def fake_verify_payment(_tx_ref):
        raise RuntimeError("Simulated verification failure")

    monkeypatch.setattr(router, "verify_payment", fake_verify_payment)

    response = await router.flutterwave_redirect_status(
        tx_ref=tx_ref,
        session=_RedirectTestSession(),
    )

    body = response.body.decode("utf-8")

    assert response.status_code == 200
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in body
    assert "<script>alert(1)</script>" not in body


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stored_user_id",
    [None, True, False, 0, -1, 12.5, "12.5", "invalid"],
)
async def test_university_invalid_user_id_blocks_finalization(
    monkeypatch, stored_user_id
):
    payment = {
        "amount_paid": "40000",
        "user_id": stored_user_id,
        "question_credits_added": 500,
        "mock_sessions_added": 0,
    }
    finalize_called = False

    async def fake_get_payment(session, tx_ref):
        return payment

    async def fake_finalize(session, **kwargs):
        nonlocal finalize_called
        finalize_called = True
        return True, {"payment_reference": "UNIVERSITY-REF123"}, 500, 0

    monkeypatch.setattr(
        router, "get_university_payment", fake_get_payment
    )
    monkeypatch.setattr(
        router, "finalize_university_payment", fake_finalize
    )

    product_type, info = await router._finalize_from_verified_data(
        object(),
        tx_ref="UNIVERSITY-REF123",
        verified={"amount": "40000"},
    )

    assert product_type == "UNIVERSITY"
    assert info["status"] == "error"
    assert info["credited_now"] is False
    assert info["reason"] in {"missing_tg_id", "invalid_tg_id"}
    assert finalize_called is False
