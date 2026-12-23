# =================================================
# routes/payments_router.py
# =================================================
import json
import html
import os
import logging
from typing import Optional
from decimal import Decimal, InvalidOperation

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from telegram import Bot, InlineKeyboardButton, InlineKeyboardMarkup

from db import get_session
from models import User
from finance_models import WithdrawalRequestORM
from helpers import get_user_by_id

from services.flutterwave_client import (
    normalize_flw_status,
    validate_flutterwave_webhook,
    verify_payment,
)
from services.trivia_payments import finalize_trivia_payment, get_trivia_payment
from services.jamb_payments import finalize_jamb_payment, get_jamb_payment
from services.mockjamb_payments import finalize_mockjamb_payment, get_mockjamb_payment
from services.mockwaec_payments import finalize_mockwaec_payment, get_mockwaec_payment
from services.waec_payment_finalizer import finalize_waec_payment, get_waec_payment
from services.university_payments import get_university_payment, finalize_university_payment
from services.finance.enums import WithdrawalStatus
from services.finance.flutterwave_payout import get_withdrawal_payout_status
from services.finance.commission_service import (
    process_referral_commission,
)
from services.finance.wallet_service import get_wallet
from handlers.finance import refresh_active_referral_wallets

logger = logging.getLogger("payments_router")
logger.setLevel(logging.INFO)

router = APIRouter()

BOT_USERNAME = os.getenv("BOT_USERNAME", "NaijaPrizeGateBot")
BOT_TOKEN = os.getenv("BOT_TOKEN")
EXAMPILOT_BOT_TOKEN = os.getenv("EXAMPILOT_BOT_TOKEN")


def _product_type_from_tx_ref(tx_ref: str) -> str:
    tx_ref = (tx_ref or "").upper().strip()

    prefixes = (
        ("UNIVERSITYMOCKCOURSE-", "UNIVERSITYMOCKCOURSE"),
        ("WAECMOCKSUBJECT-", "WAECMOCKSUBJECT"),
        ("JAMBMOCKSUBJECT-", "JAMBMOCKSUBJECT"),
        ("UNIVERSITY-", "UNIVERSITY"),
        ("JAMB-", "JAMB"),
        ("WAEC-", "WAEC"),
        ("MOCKJAMBROOMFRIEND-", "MOCKJAMB"),
        ("MOCKJAMBROOM-", "MOCKJAMB"),
        ("MOCKWAECROOMFRIEND-", "MOCKWAEC"),
        ("MOCKWAECFRIENDS-", "MOCKWAEC"),
        ("MOCKJAMB-", "MOCKJAMB"),
        ("MOCKWAEC-", "MOCKWAEC"),
        ("TRIVIA-", "TRIVIA"),
    )

    for prefix, product_type in prefixes:
        if tx_ref.startswith(prefix):
            return product_type

    return "UNKNOWN"


def _exam_pilot_url() -> str | None:
    username = os.getenv("EXAMPILOT_BOT_USERNAME", "").strip().lstrip("@")
    return f"https://t.me/{username}" if username else None


def _exam_pilot_start_url(start_payload: str) -> str | None:
    base_url = _exam_pilot_url()
    if not base_url:
        return None
    return f"{base_url}?start={start_payload}"


def _success_url(
    tx_ref: str,
    product_type: str,
    subject_code: str | None = None,
) -> str | None:
    product_type = (product_type or "").upper().strip()

    if product_type == "TRIVIA":
        return f"https://t.me/{BOT_USERNAME}?start=payok_trivia_{tx_ref}"

    payloads = {
        "JAMB": "payok_jamb",
        "WAEC": "payok_waec",
        "JAMBMOCKSUBJECT": "payok_jambmocksubject",
        "WAECMOCKSUBJECT": "payok_waecmocksubject",
        "MOCKJAMB": "payok_mockjamb",
        "MOCKWAEC": "payok_mockwaec",
        "UNIVERSITY": "payok_university",
        "UNIVERSITYMOCKCOURSE": "payok_universitymockcourse",
    }

    prefix = payloads.get(product_type)
    if not prefix:
        return None

    if product_type in {"JAMBMOCKSUBJECT", "WAECMOCKSUBJECT"} and subject_code:
        subject_code = subject_code.strip().lower()
        return _exam_pilot_start_url(f"{prefix}_{subject_code}_{tx_ref}")

    return _exam_pilot_start_url(f"{prefix}_{tx_ref}")


def _failed_url(
    tx_ref: str,
    product_type: str,
    subject_code: str | None = None,
) -> str | None:
    product_type = (product_type or "").upper().strip()

    if product_type == "TRIVIA":
        return f"https://t.me/{BOT_USERNAME}?start=payfail_trivia_{tx_ref}"

    payloads = {
        "JAMB": "payfail_jamb",
        "WAEC": "payfail_waec",
        "JAMBMOCKSUBJECT": "payfail_jambmocksubject",
        "WAECMOCKSUBJECT": "payfail_waecmocksubject",
        "MOCKJAMB": "payfail_mockjamb",
        "MOCKWAEC": "payfail_mockwaec",
        "UNIVERSITY": "payfail_university",
        "UNIVERSITYMOCKCOURSE": "payfail_universitymockcourse",
    }

    prefix = payloads.get(product_type)
    if not prefix:
        return None

    if product_type in {"JAMBMOCKSUBJECT", "WAECMOCKSUBJECT"} and subject_code:
        subject_code = subject_code.strip().lower()
        return _exam_pilot_start_url(f"{prefix}_{subject_code}_{tx_ref}")

    return _exam_pilot_start_url(f"{prefix}_{tx_ref}")


def _telegram_return_html(
    url: str | None,
    destination: str,
    outcome: str = "success",
) -> str:
    destination_text = html.escape(destination)

    if not url:
        messages = {
            "success": (
                f"Payment successful. The {destination_text} Telegram bot "
                "is not configured yet. Please contact support for access."
            ),
            "failed": (
                f"Payment was not successful. The {destination_text} Telegram "
                "bot is not configured yet. If money was deducted, contact "
                "support before trying again."
            ),
            "verified_pending": (
                "Your payment was confirmed, but your access could not be "
                "activated automatically. Please contact support with your "
                "transaction reference. Do not pay again."
            ),
            "unknown": (
                "We could not confirm your payment status because of a "
                "processing error. Please contact support or check your "
                "payment status before trying again. Do not make another "
                "payment until the status is confirmed."
            ),
        }
        return f"<p>{messages.get(outcome, messages['unknown'])}</p>"

    safe_js_url = (
        json.dumps(url)
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
    )

    return (
        f"<p>This tab will return to {destination_text} in 5 seconds...</p>"
        f"<script>setTimeout(() => window.location.href={safe_js_url}, 5000);</script>"
    )


def _telegram_return_link(url: str | None, destination: str) -> str:
    if not url:
        return ""
    safe_url = html.escape(url, quote=True)
    safe_destination = html.escape(destination)
    return f'<p><a href="{safe_url}">Return to {safe_destination}</a></p>'


def _telegram_bot_home_url(product_type: str) -> str | None:
    if product_type == "TRIVIA":
        username = str(BOT_USERNAME or "").strip().lstrip("@")
        return f"https://t.me/{username}" if username else None
    return _exam_pilot_url()


async def _send_payment_success_message(
    tg_id: int,
    product_type: str,
    amount_or_units: int,
) -> None:
    bot_token = BOT_TOKEN if product_type == "TRIVIA" else EXAMPILOT_BOT_TOKEN
    bot_name = "NaijaPrizeGate" if product_type == "TRIVIA" else "ScholarGate"

    if not bot_token:
        logger.warning(
            "%s bot token missing; skipping %s payment notification",
            bot_name,
            product_type,
        )
        return

    try:
        bot = Bot(token=bot_token)

        if product_type == "TRIVIA":
            text = (
                "🎉 *Payment Successful!*\n\n"
                f"You received *{amount_or_units}* attempt{'s' if amount_or_units != 1 else ''} 🎁\n\n"
                "You can now proceed to Play Trivia Questions."
            )
        elif product_type == "JAMB":
            text = (
                "🎉 *Payment Successful!*\n\n"
                f"You received *{amount_or_units}* JAMB question credit"
                f"{'s' if amount_or_units != 1 else ''} 📚\n\n"
                "You can now continue your JAMB Practice."
            )

        elif product_type == "WAEC":
            text = (
                "🎉 *Payment Successful!*\n\n"
                f"You received *{amount_or_units}* WAEC question credit"
                f"{'s' if amount_or_units != 1 else ''} 📚\n\n"
                "You can now continue your WAEC / NECO Practice."
            )

        elif product_type == "JAMBMOCKSUBJECT":
            text = (
                "🎉 *Payment Successful!*\n\n"
                f"You received *{amount_or_units}* mock session"
                f"{'s' if amount_or_units != 1 else ''} 🎟\n\n"
                "You can now continue your Mock UTME \\(By Subject\\)."
            )

        elif product_type == "WAECMOCKSUBJECT":
            text = (
                "🎉 *Payment Successful!*\n\n"
                "Your *Mock WAEC / NECO (By Subject)* session(s) have been added 📝\n\n"
                "You can now continue to your mock subject screen."
            )

        elif product_type == "MOCKJAMB":
            text = (
                "🎉 *Payment Successful!*\n\n"
                "Your *Mock JAMB / UTME* access has been activated 📝\n\n"
                "You can now continue to your mock exam."
            )

        elif product_type == "MOCKWAEC":
            text = (
                "🎉 *Payment Successful!*\n\n"
                "Your *Mock WAEC / NECO* access has been activated 📝\n\n"
                "You can now continue to your mock exam."
            )
        elif product_type == "UNIVERSITY":
            text = (
                "🎉 *Payment Successful!*\n\n"
                f"You received *{amount_or_units}* University question credit"
                f"{'s' if amount_or_units != 1 else ''} 📚\n\n"
                "You can now continue your University Practice."
            )

        elif product_type == "UNIVERSITYMOCKCOURSE":
            text = (
                "🎉 *Payment Successful!*\n\n"
                f"You received *{amount_or_units}* University mock session"
                f"{'s' if amount_or_units != 1 else ''} 🎫\n\n"
                "You can now continue to your University mock exam."
            )

        else:
            return

        await bot.send_message(
            chat_id=tg_id,
            text=text,
            parse_mode="Markdown",
        )

    except Exception as e:
        logger.warning("Telegram success message failed for user %s: %s", tg_id, e)



async def _send_referral_reward_notifications(
    session: AsyncSession,
    referral_notifications: list[dict],
) -> None:
    """
    Send Telegram notifications for newly processed referral commissions.

    This runs after the surrounding payment transaction has been committed.
    """

    for referral_notification in referral_notifications:
        try:
            referrer_user = await get_user_by_id(
                session,
                referral_notification["referrer_user_id"],
            )

            if not referrer_user:
                continue

            referrer_wallet = await get_wallet(
                session,
                referral_notification["referrer_user_id"],
            )

            commission_amount = Decimal(
                referral_notification["commission_amount"]
            )

            referral_bot = Bot(token=BOT_TOKEN)

            await referral_bot.send_message(
                chat_id=int(referrer_user.tg_id),
                text=(
                    "🎉 <b>Referral Reward!</b>\n\n"
                    "Someone in your referral network just played a Trivia chance! 🎯\n\n"
                    f"💰 You earned <b>₦{commission_amount:,.2f}</b>\n\n"
                    f"🔗 Generation {referral_notification.get('generation', 1)} Referral\n\n"
                    f"💳 Referral Wallet: "
                    f"<b>₦{referrer_wallet.balance:,.2f}</b>\n\n\n\n"
                    "👉 Use /start to go to the main menu."
                ),
                parse_mode="HTML",
            )

        except Exception as exc:
            logger.warning(
                "Could not send referral reward notification | "
                "referrer_user_id=%s | error=%s",
                referral_notification.get("referrer_user_id"),
                exc,
            )


async def _process_referral_commission_if_needed(
    session: AsyncSession,
    payment,
) -> None:
    """
    Process referral commission for a successfully finalized payment.

    The commission service is transaction-aware and does not commit.
    The caller owns the surrounding transaction.
    """

    if payment is None:
        return

    result = await process_referral_commission(
        session,
        payment,
    )

    if result.status == "processed":
        # ------------------------------------------------------
        # Refresh every wallet that received a commission.
        # ------------------------------------------------------

        refresh_user_ids = session.info.setdefault(
            "referral_wallet_refresh_user_ids",
            set(),
        )

        commission_recipients = (
            result.commission_recipients or []
        )

        for recipient in commission_recipients:
            referrer_user_id = recipient.get(
                "referrer_user_id"
            )

            commission_amount = recipient.get(
                "commission_amount"
            )

            if (
                referrer_user_id is None
                or commission_amount is None
                or commission_amount <= 0
            ):
                continue

            refresh_user_ids.add(referrer_user_id)

        # ------------------------------------------------------
        # Queue a notification for every commission recipient.
        # ------------------------------------------------------

        referral_notifications = session.info.setdefault(
            "referral_reward_notifications",
            [],
        )

        referral_notifications.extend(
            commission_recipients
        )

    logger.info(
        "💰 Referral commission processed | "
        "payment_id=%s | status=%s | "
        "referral_id=%s | referrer_user_id=%s | "
        "commission_amount=%s",
        payment.id,
        result.status,
        result.referral_id,
        result.referrer_user_id,
        result.commission_amount,
    )


def _verified_amount_to_int(verified: dict) -> int:
    """
    Validate a Flutterwave-verified amount before passing it
    to product finalizers that expect whole-number Naira amounts.

    Decimal amounts are checked before integer conversion.
    Fractional amounts are rejected instead of truncated.
    """

    raw_amount = verified.get("amount")

    if raw_amount is None or isinstance(raw_amount, bool):
        raise ValueError(
            "Missing or invalid verified payment amount"
        )

    try:
        amount = Decimal(str(raw_amount))

    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError(
            "Invalid verified payment amount"
        ) from exc

    if not amount.is_finite() or amount <= 0:
        raise ValueError(
            "Verified payment amount must be positive and finite"
        )

    if amount != amount.to_integral_value():
        raise ValueError(
            "Verified payment amount must be a whole Naira amount"
        )

    return int(amount)


def _validated_payment_owner_and_amount(
    payment: dict | None,
    *,
    product_type: str,
) -> tuple[int, int]:
    """Use the original payment record as authority for owner and amount."""
    if not isinstance(payment, dict):
        raise ValueError(f"{product_type} payment record not found")

    raw_user_id = payment.get("user_id")
    if raw_user_id is None or isinstance(raw_user_id, bool):
        raise ValueError(f"{product_type} payment has no valid owner")

    try:
        user_id = int(raw_user_id)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{product_type} payment has an invalid owner") from exc

    if user_id <= 0:
        raise ValueError(f"{product_type} payment has an invalid owner")

    stored_amount = _verified_amount_to_int(
        {"amount": payment.get("amount_paid")}
    )
    return user_id, stored_amount


async def _finalize_from_verified_data(
    session: AsyncSession,
    *,
    tx_ref: str,
    verified: dict,
) -> tuple[str, dict]:
    """
    Returns (product_type, info_dict)

    info_dict always contains at least:
      status, credited_now, display_amount
    """
    meta = verified.get("meta") or {}
    amount = _verified_amount_to_int(verified)
    flw_tx_id = str(verified.get("flw_tx_id") or "")

    product_type = _product_type_from_tx_ref(tx_ref)
    metadata_product_type = str(meta.get("product_type") or "").upper().strip()

    if product_type == "UNKNOWN":
        return "UNKNOWN", {
            "status": "error",
            "reason": "unknown_product_type",
            "credited_now": False,
        }

    if metadata_product_type and metadata_product_type != product_type:
        return product_type, {
            "status": "error",
            "reason": "product_type_mismatch",
            "credited_now": False,
        }

    if product_type == "JAMB":
        payment_record = await get_jamb_payment(session, tx_ref)
        user_id, stored_amount = _validated_payment_owner_and_amount(
            payment_record, product_type="JAMB"
        )
        if stored_amount != amount:
            raise ValueError("JAMB verified amount does not match original payment")

        did_credit, payment, credits, mock_sessions = await finalize_jamb_payment(
            session,
            payment_reference=tx_ref,
            user_id=user_id,
            amount_paid=amount,
            question_credits_added=None,
            mock_sessions_added=None,
        )

        if payment:
            await _process_referral_commission_if_needed(session, payment)

        return "JAMB", {
            "status": "successful" if payment else "error",
            "credited_now": did_credit,
            "credits": credits,
            "tg_id": user_id,
            "payment": payment,
            "display_amount": credits,
        }

    if product_type == "WAEC":
        payment_record = await get_waec_payment(session, tx_ref)
        user_id, stored_amount = _validated_payment_owner_and_amount(
            payment_record, product_type="WAEC"
        )
        if stored_amount != amount:
            raise ValueError("WAEC verified amount does not match original payment")

        did_credit, payment, credits, mock_sessions = await finalize_waec_payment(
            session,
            payment_reference=tx_ref,
            user_id=user_id,
            amount_paid=amount,
            question_credits_added=None,
            mock_sessions_added=None,
        )

        if payment:
            await _process_referral_commission_if_needed(session, payment)

        return "WAEC", {
            "status": "successful" if payment else "error",
            "credited_now": did_credit,
            "credits": credits,
            "mock_sessions": mock_sessions,
            "tg_id": user_id,
            "payment": payment,
            "display_amount": credits,
        }

    if product_type == "WAECMOCKSUBJECT":
        payment_record = await get_waec_payment(session, tx_ref)
        user_id, stored_amount = _validated_payment_owner_and_amount(
            payment_record, product_type="WAECMOCKSUBJECT"
        )
        if stored_amount != amount:
            raise ValueError("WAEC subject-mock amount does not match original payment")

        raw_sessions = payment_record.get("mock_sessions_added")
        if raw_sessions is None or isinstance(raw_sessions, bool):
            raise ValueError("WAEC subject-mock payment has no valid session count")
        try:
            sessions = Decimal(str(raw_sessions))
        except (InvalidOperation, TypeError, ValueError) as exc:
            raise ValueError("WAEC subject-mock session count is invalid") from exc
        if not sessions.is_finite() or sessions <= 0 or sessions != sessions.to_integral_value():
            raise ValueError("WAEC subject-mock session count is invalid")

        did_credit, payment, credits, mock_sessions = await finalize_waec_payment(
            session,
            payment_reference=tx_ref,
            user_id=user_id,
            amount_paid=amount,
            question_credits_added=0,
            mock_sessions_added=int(sessions),
        )

        if payment:
            await _process_referral_commission_if_needed(session, payment)

        return "WAECMOCKSUBJECT", {
            "status": "successful" if payment else "error",
            "credited_now": did_credit,
            "credits": credits,
            "mock_sessions": mock_sessions,
            "tg_id": user_id,
            "payment": payment,
            "display_amount": mock_sessions,
        }

    if product_type == "JAMBMOCKSUBJECT":
        payment_record = await get_jamb_payment(session, tx_ref)
        user_id, stored_amount = _validated_payment_owner_and_amount(
            payment_record, product_type="JAMBMOCKSUBJECT"
        )
        if stored_amount != amount:
            raise ValueError("JAMB subject-mock amount does not match original payment")

        raw_sessions = payment_record.get("mock_sessions_added")
        if raw_sessions is None or isinstance(raw_sessions, bool):
            raise ValueError("JAMB subject-mock payment has no valid session count")
        try:
            sessions = Decimal(str(raw_sessions))
        except (InvalidOperation, TypeError, ValueError) as exc:
            raise ValueError("JAMB subject-mock session count is invalid") from exc
        if not sessions.is_finite() or sessions <= 0 or sessions != sessions.to_integral_value():
            raise ValueError("JAMB subject-mock session count is invalid")

        did_credit, payment, credits, mock_sessions = await finalize_jamb_payment(
            session,
            payment_reference=tx_ref,
            user_id=user_id,
            amount_paid=amount,
            question_credits_added=0,
            mock_sessions_added=int(sessions),
        )

        if payment:
            await _process_referral_commission_if_needed(session, payment)

        return "JAMBMOCKSUBJECT", {
            "status": "successful" if payment else "error",
            "credited_now": did_credit,
            "credits": credits,
            "mock_sessions": mock_sessions,
            "tg_id": user_id,
            "payment": payment,
            "display_amount": mock_sessions,
        }

    if product_type == "MOCKJAMB":
        payment_record = await get_mockjamb_payment(session, tx_ref)
        user_id, stored_amount = _validated_payment_owner_and_amount(
            payment_record, product_type="MOCKJAMB"
        )
        if stored_amount != amount:
            raise ValueError("Mock JAMB amount does not match original payment")

        did_finalize, payment = await finalize_mockjamb_payment(
            session,
            payment_reference=tx_ref,
            user_id=user_id,
        )

        if payment:
            await _process_referral_commission_if_needed(session, payment)

        return "MOCKJAMB", {
            "status": "successful" if payment else "error",
            "credited_now": did_finalize,
            "tg_id": user_id,
            "payment": payment,
            "display_amount": amount,
        }

    if product_type == "MOCKWAEC":
        payment_record = await get_mockwaec_payment(session, tx_ref)
        user_id, stored_amount = _validated_payment_owner_and_amount(
            payment_record, product_type="MOCKWAEC"
        )
        if stored_amount != amount:
            raise ValueError("Mock WAEC amount does not match original payment")

        did_finalize, payment = await finalize_mockwaec_payment(
            session,
            payment_reference=tx_ref,
            user_id=user_id,
        )

        if payment:
            await _process_referral_commission_if_needed(session, payment)

        return "MOCKWAEC", {
            "status": "successful" if payment else "error",
            "credited_now": did_finalize,
            "tg_id": user_id,
            "payment": payment,
            "display_amount": amount,
        }

    if product_type in {"UNIVERSITY", "UNIVERSITYMOCKCOURSE"}:
        payment = await get_university_payment(session, tx_ref)

        if not payment:
            return product_type, {
                "status": "error",
                "reason": "unknown_university_payment_reference",
                "credited_now": False,
            }

        stored_amount_raw = payment.get("amount_paid")

        if stored_amount_raw is None or isinstance(stored_amount_raw, bool):
            return product_type, {
                "status": "error",
                "reason": "missing_or_invalid_stored_amount",
                "credited_now": False,
            }

        try:
            stored_amount_decimal = Decimal(str(stored_amount_raw))
        except (InvalidOperation, TypeError, ValueError):
            return product_type, {
                "status": "error",
                "reason": "invalid_stored_amount",
                "credited_now": False,
            }

        if (
            not stored_amount_decimal.is_finite()
            or stored_amount_decimal <= 0
            or stored_amount_decimal != stored_amount_decimal.to_integral_value()
        ):
            return product_type, {
                "status": "error",
                "reason": "invalid_stored_amount",
                "credited_now": False,
            }

        stored_amount = int(stored_amount_decimal)

        if stored_amount != amount:
            logger.error(
                "University payment amount mismatch for %s: "
                "stored=%s, verified=%s",
                tx_ref,
                stored_amount,
                amount,
            )
            return product_type, {
                "status": "error",
                "reason": "university_amount_mismatch",
                "credited_now": False,
            }

        tg_id_raw = payment.get("user_id")
        if tg_id_raw is None:
            return product_type, {
                "status": "error",
                "reason": "missing_tg_id",
                "credited_now": False,
            }

        if isinstance(tg_id_raw, bool):
            return product_type, {
                "status": "error",
                "reason": "invalid_tg_id",
                "credited_now": False,
            }

        try:
            tg_id_decimal = Decimal(str(tg_id_raw))
        except (InvalidOperation, TypeError, ValueError):
            return product_type, {
                "status": "error",
                "reason": "invalid_tg_id",
                "credited_now": False,
            }

        if (
            not tg_id_decimal.is_finite()
            or tg_id_decimal <= 0
            or tg_id_decimal != tg_id_decimal.to_integral_value()
        ):
            return product_type, {
                "status": "error",
                "reason": "invalid_tg_id",
                "credited_now": False,
            }

        tg_id = int(tg_id_decimal)

        stored_credits = int(payment.get("question_credits_added") or 0)
        stored_mock_sessions = int(payment.get("mock_sessions_added") or 0)

        did_credit, latest_payment, credits, mock_sessions = (
            await finalize_university_payment(
                session,
                payment_reference=tx_ref,
                user_id=tg_id,
                amount_paid=amount,
                question_credits_added=stored_credits,
                mock_sessions_added=stored_mock_sessions,
            )
        )

        return product_type, {
            "status": "successful" if latest_payment else "error",
            "credited_now": did_credit,
            "credits": credits,
            "mock_sessions": mock_sessions,
            "tg_id": int(tg_id_raw),
            "payment": latest_payment,
            "display_amount": mock_sessions if mock_sessions > 0 else credits,
        }

    if product_type == "TRIVIA":
        existing = await get_trivia_payment(session, tx_ref)
        username = (meta.get("username") or "Unknown")[:64]

        if existing is None:
            return "TRIVIA", {
                "status": "error",
                "reason": "missing_payment_record",
                "credited_now": False,
            }

        stored_amount = _verified_amount_to_int(
            {"amount": existing.amount}
        )
        if stored_amount != amount:
            return "TRIVIA", {
                "status": "error",
                "reason": "payment_amount_mismatch",
                "credited_now": False,
            }

        if existing.tg_id is None or isinstance(existing.tg_id, bool):
            return "TRIVIA", {
                "status": "error",
                "reason": "missing_tg_id",
                "credited_now": False,
            }

        tg_id = int(existing.tg_id)

        did_credit, payment, tries = await finalize_trivia_payment(
            session,
            tx_ref=tx_ref,
            amount=amount,
            tg_id=tg_id,
            username=username,
            flw_tx_id=flw_tx_id,
        )

        if payment:
            await _process_referral_commission_if_needed(
                session,
                payment,
            )

        return "TRIVIA", {
            "status": "successful" if payment else "error",
            "credited_now": did_credit,
            "tries": tries,
            "tg_id": int(tg_id_raw),
            "payment": payment,
            "display_amount": tries,
        }

    return product_type or "UNKNOWN", {
        "status": "error",
        "reason": "unknown_product_type",
        "credited_now": False,
    }


@router.post("/flw/webhook")
async def flutterwave_webhook(
    request: Request,
    session: AsyncSession = Depends(get_session),
):
    raw_body = await request.body()
    body_str = raw_body.decode("utf-8", errors="ignore")

    if not validate_flutterwave_webhook(
        {k.lower(): v for k, v in request.headers.items()},
        body_str,
    ):
        raise HTTPException(status_code=403)

    payload = await request.json()
    data = payload.get("data") or {}

    event = (
        payload.get("event")
        or payload.get("type")
        or ""
    ).lower().strip()

    tx_ref = str(data.get("tx_ref") or "").strip()
    flw_status = normalize_flw_status(data.get("status"))

    logger.info(
        "🔔 Flutterwave webhook received | event=%s | tx_ref=%s | status=%s",
        event,
        tx_ref,
        flw_status,
    )

    # ============================================================
    # FLUTTERWAVE WITHDRAWAL / PAYOUT WEBHOOK
    # ============================================================
    if event == "transfer.disburse":
        transfer_id = str(data.get("id") or "").strip()

        provider_reference = str(
            data.get("reference") or ""
        ).strip()

        webhook_status = str(
            data.get("status") or ""
        ).upper().strip()

        try:
            webhook_amount = Decimal(
                str(data.get("amount"))
            )
        except Exception:
            webhook_amount = None

        webhook_currency = str(
            data.get("currency")
            or data.get("source_currency")
            or ""
        ).upper().strip()

        logger.info(
            "💸 Flutterwave payout webhook | "
            "transfer_id=%s | reference=%s | status=%s | amount=%s | currency=%s",
            transfer_id,
            provider_reference,
            webhook_status,
            webhook_amount,
            webhook_currency,
        )

        # --------------------------------------------------------
        # FIND OUR WITHDRAWAL
        # --------------------------------------------------------
        withdrawal = None

        # Primary match:
        # Flutterwave webhook data.id is the transfer ID,
        # which we store as provider_reference.
        if transfer_id:
            result = await session.execute(
                select(WithdrawalRequestORM)
                .where(
                    WithdrawalRequestORM.provider_reference
                    == transfer_id
                )
                .with_for_update()
            )
            withdrawal = result.scalar_one_or_none()

        # Fallback match:
        # Flutterwave webhook data.reference is our merchant
        # reference, which we store as payment_reference.
        if withdrawal is None and provider_reference:
            result = await session.execute(
                select(WithdrawalRequestORM)
                .where(
                    WithdrawalRequestORM.payment_reference
                    == provider_reference
                )
                .with_for_update()
            )
            withdrawal = result.scalar_one_or_none()

        if withdrawal is None:
            # A retry replaces the active provider/payment
            # references. Flutterwave may still deliver a
            # late webhook for the previous payout attempt.
            #
            # Recognize that old transaction and ignore it
            # safely without changing the current withdrawal.
            old_attempt_withdrawal = None

            if transfer_id:
                result = await session.execute(
                    select(WithdrawalRequestORM).where(
                        WithdrawalRequestORM.admin_note.contains(
                            f"[FLW_RETRY_OLD_TRANSFER:{transfer_id}]"
                        )
                    )
                )
                old_attempt_withdrawal = (
                    result.scalar_one_or_none()
                )

            if (
                old_attempt_withdrawal is None
                and provider_reference
            ):
                result = await session.execute(
                    select(WithdrawalRequestORM).where(
                        WithdrawalRequestORM.admin_note.contains(
                            f"[FLW_RETRY_OLD_REFERENCE:{provider_reference}]"
                        )
                    )
                )
                old_attempt_withdrawal = (
                    result.scalar_one_or_none()
                )

            if old_attempt_withdrawal is not None:
                logger.info(
                    "Ignoring late Flutterwave webhook for "
                    "previous payout attempt | withdrawal=%s | "
                    "transfer_id=%s | reference=%s",
                    old_attempt_withdrawal.id,
                    transfer_id,
                    provider_reference,
                )

                return JSONResponse(
                    {
                        "status": "ok",
                        "message": (
                            "Late webhook for previous "
                            "payout attempt ignored"
                        ),
                    }
                )

            logger.warning(
                "⚠️ Flutterwave payout webhook does not match "
                "any withdrawal | transfer_id=%s | reference=%s",
                transfer_id,
                provider_reference,
            )

            return JSONResponse(
                {
                    "status": "ok",
                    "message": "Withdrawal not found",
                }
            )

        logger.info(
            "💸 Flutterwave payout webhook matched withdrawal %s",
            withdrawal.id,
        )

        # --------------------------------------------------------
        # ALREADY COMPLETED
        # --------------------------------------------------------
        if withdrawal.status == WithdrawalStatus.COMPLETED:
            return JSONResponse(
                {
                    "status": "ok",
                    "message": "Withdrawal already completed",
                }
            )

        # --------------------------------------------------------
        # ONLY PROCESS WITHDRAWALS CURRENTLY PROCESSING
        # --------------------------------------------------------
        if withdrawal.status != WithdrawalStatus.PROCESSING:
            logger.info(
                "Ignoring payout webhook for withdrawal %s "
                "because internal status is %s",
                withdrawal.id,
                withdrawal.status,
            )

            return JSONResponse(
                {
                    "status": "ok",
                    "message": "Withdrawal not processing",
                }
            )

        # --------------------------------------------------------
        # INDEPENDENTLY VERIFY THE PAYOUT WITH FLUTTERWAVE
        # --------------------------------------------------------
        provider_result = await get_withdrawal_payout_status(
            provider_reference=withdrawal.provider_reference
        )

        if not provider_result.get("ok"):
            logger.error(
                "❌ Could not independently verify Flutterwave "
                "payout | withdrawal=%s | result=%s",
                withdrawal.id,
                provider_result,
            )

            return JSONResponse(
                {
                    "status": "error",
                    "message": "Could not verify payout",
                },
                status_code=500,
            )

        provider = provider_result.get("data") or {}

        verified_transfer_id = str(
            provider.get("transfer_id") or ""
        ).strip()

        verified_reference = str(
            provider.get("reference") or ""
        ).strip()

        verified_status = str(
            provider.get("status") or ""
        ).upper().strip()

        try:
            verified_amount = Decimal(
                str(provider.get("amount"))
            )
        except Exception:
            verified_amount = None

        verified_currency = str(
            provider.get("currency") or ""
        ).upper().strip()

        logger.info(
            "🔎 Flutterwave payout independently verified | "
            "withdrawal=%s | transfer_id=%s | reference=%s | "
            "status=%s | amount=%s | currency=%s",
            withdrawal.id,
            verified_transfer_id,
            verified_reference,
            verified_status,
            verified_amount,
            verified_currency,
        )

        # --------------------------------------------------------
        # VERIFY TRANSFER ID
        # --------------------------------------------------------
        if (
            transfer_id
            and verified_transfer_id
            and transfer_id != verified_transfer_id
        ):
            logger.error(
                "❌ Flutterwave transfer ID mismatch | "
                "withdrawal=%s | webhook=%s | verified=%s",
                withdrawal.id,
                transfer_id,
                verified_transfer_id,
            )

            return JSONResponse(
                {
                    "status": "error",
                    "message": "Transfer ID mismatch",
                },
                status_code=500,
            )

        # --------------------------------------------------------
        # VERIFY AMOUNT
        # --------------------------------------------------------
        if (
            verified_amount is None
            or verified_amount
            != Decimal(str(withdrawal.amount))
        ):
            logger.error(
                "❌ Flutterwave payout amount mismatch | "
                "withdrawal=%s | expected=%s | verified=%s",
                withdrawal.id,
                withdrawal.amount,
                verified_amount,
            )

            return JSONResponse(
                {
                    "status": "error",
                    "message": "Amount mismatch",
                },
                status_code=500,
            )

        # --------------------------------------------------------
        # VERIFY CURRENCY
        # --------------------------------------------------------
        if verified_currency != "NGN":
            logger.error(
                "❌ Flutterwave payout currency mismatch | "
                "withdrawal=%s | currency=%s",
                withdrawal.id,
                verified_currency,
            )

            return JSONResponse(
                {
                    "status": "error",
                    "message": "Currency mismatch",
                },
                status_code=500,
            )

        # --------------------------------------------------------
        # VERIFY REFERENCE
        # --------------------------------------------------------
        if (
            withdrawal.payment_reference
            and verified_reference
            and withdrawal.payment_reference
            != verified_reference
        ):
            logger.error(
                "❌ Flutterwave payout reference mismatch | "
                "withdrawal=%s | expected=%s | verified=%s",
                withdrawal.id,
                withdrawal.payment_reference,
                verified_reference,
            )

            return JSONResponse(
                {
                    "status": "error",
                    "message": "Reference mismatch",
                },
                status_code=500,
            )

        # --------------------------------------------------------
        # FAILED PAYOUT
        #
        # DO NOT AUTOMATICALLY RETRY.
        # Notify Admin immediately and let Admin press Retry.
        # --------------------------------------------------------
        if verified_status in {"FAILED", "EXPIRED"}:
            logger.warning(
                "❌ Flutterwave payout failed | withdrawal=%s | status=%s",
                withdrawal.id,
                verified_status,
            )

            admin_user_id = os.getenv("ADMIN_USER_ID")
            bot_token = os.getenv("BOT_TOKEN")

            notification_key = verified_reference or verified_transfer_id
            notification_marker = (
                f"[FLW_WEBHOOK_FAILED_NOTIFIED:{notification_key}]"
            )

            # Prevent duplicate Admin notifications for the same
            # failed payout webhook.
            if notification_marker not in (withdrawal.admin_note or ""):
                if not admin_user_id or not bot_token:
                    logger.error(
                        "❌ Cannot notify Admin about failed payout: "
                        "ADMIN_USER_ID or BOT_TOKEN is missing"
                    )
                    return JSONResponse(
                        {
                            "status": "error",
                            "message": "Admin notification configuration missing",
                        },
                        status_code=500,
                    )

                admin_message = (
                    "⚠️ <b>Flutterwave Payout Failed</b>\n\n"
                    f"<b>Status:</b> {verified_status}\n"
                    f"<b>Amount:</b> ₦{verified_amount:,.2f}\n"
                    f"<b>Withdrawal ID:</b> {withdrawal.id}\n"
                    f"<b>Provider Transfer ID:</b> {verified_transfer_id}\n"
                    f"<b>Provider Reference:</b> {verified_reference}\n\n"
                    "Flutterwave has confirmed that this payout failed.\n"
                    "No automatic retry was performed.\n\n"
                    "Please review the failure and use the button below "
                    "to retry the payout if appropriate."
                )

                keyboard = InlineKeyboardMarkup(
                    [
                        [
                            InlineKeyboardButton(
                                "🔄 Retry Failed Payout",
                                callback_data=(
                                    f"admin_withdrawal:retry:{withdrawal.id}"
                                ),
                            )
                        ]
                    ]
                )

                try:
                    bot = Bot(token=bot_token)

                    await bot.send_message(
                        chat_id=int(admin_user_id),
                        text=admin_message,
                        parse_mode="HTML",
                        reply_markup=keyboard,
                    )

                    logger.info(
                        "✅ Admin notified of failed Flutterwave payout | "
                        "withdrawal=%s | status=%s",
                        withdrawal.id,
                        verified_status,
                    )

                    withdrawal.admin_note = (
                        f"{withdrawal.admin_note or ''}\n"
                        f"{notification_marker}"
                    ).strip()

                    await session.commit()

                except Exception:
                    logger.exception(
                        "❌ Failed to notify Admin about failed payout | "
                        "withdrawal=%s",
                        withdrawal.id,
                    )

                    # Return an error so Flutterwave can retry the webhook.
                    return JSONResponse(
                        {
                            "status": "error",
                            "message": "Failed to notify Admin",
                        },
                        status_code=500,
                    )

            return JSONResponse(
                {
                    "status": "ok",
                    "message": (
                        "Payout failed; Admin notified and awaiting retry"
                    ),
                }
            )

        # --------------------------------------------------------
        # STILL PENDING / PROCESSING / UNKNOWN
        # --------------------------------------------------------
        if verified_status not in {
            "SUCCESSFUL",
            "SUCCESS",
        }:
            logger.info(
                "⏳ Flutterwave payout not yet successful | "
                "withdrawal=%s | status=%s",
                withdrawal.id,
                verified_status,
            )

            return JSONResponse(
                {
                    "status": "ok",
                    "message": "Payout not yet successful",
                }
            )

        # ========================================================
        # PAYOUT IS SUCCESSFUL
        #
        # VERY IMPORTANT:
        #
        # DO NOT COMPLETE THE WITHDRAWAL HERE.
        #
        # We only notify Admin.
        # Admin must press Confirm Payout / Complete.
        # ========================================================

        existing_note = withdrawal.admin_note or ""

        notification_marker = (
            f"[FLW_WEBHOOK_NOTIFIED:{verified_reference}]"
        )

        # Prevent duplicate Admin notifications.
        if notification_marker in existing_note:
            logger.info(
                "ℹ️ Admin already notified for withdrawal %s",
                withdrawal.id,
            )

            return JSONResponse(
                {
                    "status": "ok",
                    "message": "Admin already notified",
                }
            )

        admin_user_id = os.getenv("ADMIN_USER_ID")
        bot_token = os.getenv("BOT_TOKEN")

        if not admin_user_id or not bot_token:
            logger.error(
                "❌ ADMIN_USER_ID or BOT_TOKEN is missing; "
                "cannot notify Admin | withdrawal=%s",
                withdrawal.id,
            )

            return JSONResponse(
                {
                    "status": "error",
                    "message": "Admin notification not configured",
                },
                status_code=500,
            )

        admin_message = (
            "💸 <b>Flutterwave Payout Verified</b>\n\n"
            f"💰 Amount: ₦"
            f"{Decimal(str(withdrawal.amount)):,.2f}\n"
            f"🏦 Bank: {withdrawal.bank_name}\n"
            f"👤 Account Name: {withdrawal.account_name}\n"
            f"🔢 Account Number: {withdrawal.account_number}\n\n"
            f"🆔 Withdrawal ID: "
            f"<code>{withdrawal.id}</code>\n"
            f"🔗 Provider Transfer ID: "
            f"<code>{verified_transfer_id}</code>\n"
            f"📌 Reference: "
            f"<code>{verified_reference}</code>\n\n"
            "✅ Flutterwave independently confirmed this payout "
            "as <b>SUCCESSFUL</b>.\n\n"
            "⚠️ The withdrawal is STILL "
            "<b>PROCESSING</b>.\n"
            "⚠️ Wallet funds have NOT been consumed yet.\n\n"
            "Please verify and use "
            "<b>💰 Confirm Payout / Complete</b> "
            "to finalize it."
        )

        keyboard = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        "💰 Confirm Payout / Complete",
                        callback_data=(
                            "admin_withdrawal:complete:"
                            f"{withdrawal.id}"
                        ),
                    )
                ],
            ]
        )

        # --------------------------------------------------------
        # SEND ADMIN NOTIFICATION
        # --------------------------------------------------------
        try:
            bot = Bot(token=bot_token)

            await bot.send_message(
                chat_id=int(admin_user_id),
                text=admin_message,
                parse_mode="HTML",
                reply_markup=keyboard,
            )

        except Exception:
            logger.exception(
                "❌ Failed to notify Admin about payout "
                "withdrawal=%s",
                withdrawal.id,
            )

            # Returning 500 allows Flutterwave to retry the webhook.
            return JSONResponse(
                {
                    "status": "error",
                    "message": "Admin notification failed",
                },
                status_code=500,
            )

        # --------------------------------------------------------
        # RECORD THAT ADMIN WAS NOTIFIED
        #
        # IMPORTANT:
        # We STILL DO NOT mark the withdrawal COMPLETED.
        # --------------------------------------------------------
        if existing_note:
            withdrawal.admin_note = (
                f"{existing_note}\n{notification_marker}"
            )
        else:
            withdrawal.admin_note = notification_marker

        await session.commit()

        logger.info(
            "✅ Admin notified of verified Flutterwave payout | "
            "withdrawal=%s | status remains PROCESSING",
            withdrawal.id,
        )

        return JSONResponse(
            {
                "status": "ok",
                "message": "Payout verified and Admin notified",
            }
        )

    # ============================================================
    # EXISTING COLLECTION PAYMENT WEBHOOK
    # ============================================================

    if event != "charge.completed" or not tx_ref:
        return JSONResponse({"status": "ignored"})

    if flw_status != "successful":
        return JSONResponse({"status": "ignored"})

    try:
        verified = await verify_payment(tx_ref)

        if not isinstance(verified, dict):
            raise ValueError("Flutterwave verification returned an invalid response")

        if normalize_flw_status(verified.get("status")) != "successful":
            raise ValueError("Flutterwave transaction verification was unsuccessful")

        verified_tx_ref = str(verified.get("tx_ref") or "").strip()
        if verified_tx_ref != tx_ref:
            raise ValueError("Flutterwave transaction reference mismatch")

        verified_currency = str(
            verified.get("currency") or ""
        ).upper().strip()
        if verified_currency != "NGN":
            raise ValueError("Flutterwave transaction currency is not NGN")

        product_type, info = await _finalize_from_verified_data(
            session,
            tx_ref=tx_ref,
            verified=verified,
        )

        await session.commit()

        refresh_user_ids = session.info.pop(
            "referral_wallet_refresh_user_ids",
            set(),
        )

        referral_notifications = session.info.pop(
            "referral_reward_notifications",
            [],
        )

    except Exception as e:
        await session.rollback()

        logger.exception(
            "❌ Webhook finalization failed | tx_ref=%s | err=%s",
            tx_ref,
            e,
        )

        return JSONResponse({"status": "error"})

    if refresh_user_ids:
        await refresh_active_referral_wallets(
            refresh_user_ids,
        )

    await _send_referral_reward_notifications(
        session,
        referral_notifications,
    )

    if info.get("status") != "successful":
        return JSONResponse(
            {
                "status": "error",
                "reason": info.get("reason"),
            }
        )

    if info.get("credited_now"):
        if product_type == "JAMB":
            await _send_payment_success_message(
                tg_id=int(info["tg_id"]),
                product_type="JAMB",
                amount_or_units=int(info["credits"]),
            )

        elif product_type == "WAEC":
            await _send_payment_success_message(
                tg_id=int(info["tg_id"]),
                product_type="WAEC",
                amount_or_units=int(info["credits"]),
            )

        elif product_type == "JAMBMOCKSUBJECT":
            await _send_payment_success_message(
                tg_id=int(info["tg_id"]),
                product_type="JAMBMOCKSUBJECT",
                amount_or_units=int(info["mock_sessions"]),
            )

        elif product_type == "WAECMOCKSUBJECT":
            await _send_payment_success_message(
                tg_id=int(info["tg_id"]),
                product_type="WAECMOCKSUBJECT",
                amount_or_units=int(info["mock_sessions"]),
            )

        elif product_type == "TRIVIA":
            await _send_payment_success_message(
                tg_id=int(info["tg_id"]),
                product_type="TRIVIA",
                amount_or_units=int(info["tries"]),
            )

        elif product_type == "MOCKJAMB":
            await _send_payment_success_message(
                tg_id=int(info["tg_id"]),
                product_type="MOCKJAMB",
                amount_or_units=int(
                    info.get("display_amount") or 0
                ),
            )

        elif product_type == "MOCKWAEC":
            await _send_payment_success_message(
                tg_id=int(info["tg_id"]),
                product_type="MOCKWAEC",
                amount_or_units=int(
                    info.get("display_amount") or 0
                ),
            )

        elif product_type == "UNIVERSITY":
            await _send_payment_success_message(
                tg_id=int(info["tg_id"]),
                product_type="UNIVERSITY",
                amount_or_units=int(info.get("credits") or 0),
            )

        elif product_type == "UNIVERSITYMOCKCOURSE":
            await _send_payment_success_message(
                tg_id=int(info["tg_id"]),
                product_type="UNIVERSITYMOCKCOURSE",
                amount_or_units=int(info.get("mock_sessions") or 0),
            )

    return JSONResponse({"status": "success"})


@router.get("/flw/redirect", response_class=HTMLResponse)
async def flutterwave_redirect(
    tx_ref: str = Query(...),
    status: Optional[str] = None,
    transaction_id: Optional[str] = None,
    session: AsyncSession = Depends(get_session),
):
    del status, transaction_id
    safe_tx_ref = html.escape(tx_ref)

    product_type_hint = _product_type_from_tx_ref(tx_ref)
    success_url = _success_url(tx_ref, product_type_hint)
    failed_url = _failed_url(tx_ref, product_type_hint)

    try:
        verified = await verify_payment(tx_ref)
        verify_status = normalize_flw_status(verified.get("status"))

        logger.info(
            "🌐 Redirect verify | tx_ref=%s | verify_status=%s",
            tx_ref,
            verify_status,
        )

        if verify_status == "successful":
            product_type, info = await _finalize_from_verified_data(
                session,
                tx_ref=tx_ref,
                verified=verified,
            )

            await session.commit()

            refresh_user_ids = session.info.pop(
                "referral_wallet_refresh_user_ids",
                set(),
            )

            if refresh_user_ids:
                await refresh_active_referral_wallets(
                    refresh_user_ids,
                )

            referral_notifications = session.info.pop(
                "referral_reward_notifications",
                [],
            )

            await _send_referral_reward_notifications(
                session,
                referral_notifications,
            )

            subject_code = str((verified.get("meta") or {}).get("subject_code") or "").strip().lower()
            success_url = _success_url(tx_ref, product_type, subject_code)
            failed_url = _failed_url(tx_ref, product_type, subject_code)

            logger.info(
                "↩️ Redirect target chosen | tx_ref=%s | product_type=%s | success_url=%s",
                tx_ref,
                product_type,
                success_url,
            )

            if info.get("status") == "successful":
                if info.get("credited_now"):
                    if product_type == "JAMB":
                        await _send_payment_success_message(
                            tg_id=int(info["tg_id"]),
                            product_type="JAMB",
                            amount_or_units=int(info["credits"]),
                        )
                    elif product_type == "WAEC":
                        await _send_payment_success_message(
                            tg_id=int(info["tg_id"]),
                            product_type="WAEC",
                            amount_or_units=int(info["credits"]),
                        )
                    elif product_type == "JAMBMOCKSUBJECT":
                        await _send_payment_success_message(
                            tg_id=int(info["tg_id"]),
                            product_type="JAMBMOCKSUBJECT",
                            amount_or_units=int(info["mock_sessions"]),
                        )
                    elif product_type == "WAECMOCKSUBJECT":
                        await _send_payment_success_message(
                            tg_id=int(info["tg_id"]),
                            product_type="WAECMOCKSUBJECT",
                            amount_or_units=int(info["mock_sessions"]),
                        )
                    elif product_type == "TRIVIA":
                        await _send_payment_success_message(
                            tg_id=int(info["tg_id"]),
                            product_type="TRIVIA",
                            amount_or_units=int(info["tries"]),
                        )
                    elif product_type == "MOCKJAMB":
                        await _send_payment_success_message(
                            tg_id=int(info["tg_id"]),
                            product_type="MOCKJAMB",
                            amount_or_units=int(info.get("display_amount") or 0),
                        )

                    elif product_type == "MOCKWAEC":
                        await _send_payment_success_message(
                            tg_id=int(info["tg_id"]),
                            product_type="MOCKWAEC",
                            amount_or_units=int(info.get("display_amount") or 0),
                        )

                    elif product_type == "UNIVERSITY":
                        await _send_payment_success_message(
                            tg_id=int(info["tg_id"]),
                            product_type="UNIVERSITY",
                            amount_or_units=int(info.get("credits") or 0),
                        )
                    elif product_type == "UNIVERSITYMOCKCOURSE":
                        await _send_payment_success_message(
                            tg_id=int(info["tg_id"]),
                            product_type="UNIVERSITYMOCKCOURSE",
                            amount_or_units=int(info.get("mock_sessions") or 0),
                        )

                if product_type == "JAMBMOCKSUBJECT":
                    mock_sessions = int(info.get("mock_sessions") or 0)
                    return HTMLResponse(f"""
                        <html><body style="font-family: Arial, sans-serif; text-align:center; padding:40px;">
                        <h2 style="color:green;">✅ Mock UTME \\(By Subject\\) Payment Successful</h2>
                        <p>Transaction Reference: <b>{safe_tx_ref}</b></p>
                        <p>🎟 You’ve been credited with <b>{mock_sessions} mock session{'s' if mock_sessions != 1 else ''}</b>.</p>
                        {_telegram_return_html(success_url, "ScholarGate" if product_type != "TRIVIA" else "NaijaPrizeGate")}
                        </body></html>
                    """, status_code=200)

                if product_type == "WAECMOCKSUBJECT":
                    mock_sessions = int(info.get("mock_sessions") or 0)
                    return HTMLResponse(f"""
                        <html><body style="font-family: Arial, sans-serif; text-align:center; padding:40px;">
                        <h2 style="color:green;">✅ Mock WAEC / NECO (By Subject) Payment Successful</h2>
                        <p>Transaction Reference: <b>{safe_tx_ref}</b></p>
                        <p>🎟 You’ve been credited with <b>{mock_sessions} mock session{'s' if mock_sessions != 1 else ''}</b>.</p>
                        {_telegram_return_html(success_url, "ScholarGate" if product_type != "TRIVIA" else "NaijaPrizeGate")}
                        </body></html>
                    """, status_code=200)

                if product_type == "MOCKJAMB":
                    return HTMLResponse(f"""
                        <html><body style="font-family: Arial, sans-serif; text-align:center; padding:40px;">
                        <h2 style="color:green;">✅ Mock JAMB / UTME Payment Successful</h2>
                        <p>Transaction Reference: <b>{safe_tx_ref}</b></p>
                        <p>📝 Your Mock JAMB / UTME access has been activated.</p>
                        {_telegram_return_html(success_url, "ScholarGate" if product_type != "TRIVIA" else "NaijaPrizeGate")}
                        </body></html>
                    """, status_code=200)

                if product_type == "MOCKWAEC":
                    return HTMLResponse(f"""
                        <html><body style="font-family: Arial, sans-serif; text-align:center; padding:40px;">
                        <h2 style="color:green;">✅ Mock WAEC / NECO Payment Successful</h2>
                        <p>Transaction Reference: <b>{safe_tx_ref}</b></p>
                        <p>📝 Your Mock WAEC / NECO access has been activated.</p>
                        {_telegram_return_html(success_url, "ScholarGate" if product_type != "TRIVIA" else "NaijaPrizeGate")}
                        </body></html>
                    """, status_code=200)

                if product_type == "JAMB":
                    credits = int(info.get("credits") or 0)
                    return HTMLResponse(f"""
                        <html><body style="font-family: Arial, sans-serif; text-align:center; padding:40px;">
                        <h2 style="color:green;">✅ JAMB Payment Successful</h2>
                        <p>Transaction Reference: <b>{safe_tx_ref}</b></p>
                        <p>📚 You’ve been credited with <b>{credits} JAMB question credits</b>.</p>
                        {_telegram_return_html(success_url, "ScholarGate" if product_type != "TRIVIA" else "NaijaPrizeGate")}
                        </body></html>
                    """, status_code=200)

                if product_type == "WAEC":
                    credits = int(info.get("credits") or 0)
                    return HTMLResponse(f"""
                        <html><body style="font-family: Arial, sans-serif; text-align:center; padding:40px;">
                        <h2 style="color:green;">✅ WAEC Payment Successful</h2>
                        <p>Transaction Reference: <b>{safe_tx_ref}</b></p>
                        <p>📚 You’ve been credited with <b>{credits} WAEC question credits</b>.</p>
                        {_telegram_return_html(success_url, "ScholarGate" if product_type != "TRIVIA" else "NaijaPrizeGate")}
                        </body></html>
                    """, status_code=200)

                if product_type in {"UNIVERSITY", "UNIVERSITYMOCKCOURSE"}:
                    credits = int(info.get("credits") or 0)
                    mock_sessions = int(info.get("mock_sessions") or 0)
                    benefit_text = (
                        f"{mock_sessions} university mock session{'s' if mock_sessions != 1 else ''}"
                        if mock_sessions > 0
                        else f"{credits} university question credits"
                    )
                    return HTMLResponse(f"""
                        <html><body style="font-family: Arial, sans-serif; text-align:center; padding:40px;">
                        <h2 style="color:green;">University Payment Successful</h2>
                        <p>Transaction Reference: <b>{safe_tx_ref}</b></p>
                        <p>You have been credited with <b>{benefit_text}</b>.</p>
                        {_telegram_return_html(success_url, "ScholarGate")}
                        </body></html>
                    """, status_code=200)

                tries = int(info.get("tries") or 0)
                credited_text = f"{tries} spin{'s' if tries > 1 else ''}"
                return HTMLResponse(f"""
                    <html><body style="font-family: Arial, sans-serif; text-align:center; padding:40px;">
                    <h2 style="color:green;">✅ Payment Successful</h2>
                    <p>Transaction Reference: <b>{safe_tx_ref}</b></p>
                    <p>🎁 You’ve been credited with <b>{credited_text}</b>! 🎉</p>
                    {_telegram_return_html(success_url, "ScholarGate" if product_type != "TRIVIA" else "NaijaPrizeGate")}
                    </body></html>
                """, status_code=200)

            return HTMLResponse(f"""
                <html><body style="font-family: Arial, sans-serif; text-align:center; padding:40px;">
                <h2 style="color:red;">❌ Payment Processing Error</h2>
                <p>Transaction Reference: <b>{safe_tx_ref}</b></p>
                <p>We confirmed the payment, but local crediting failed.</p>
                {_telegram_return_html(None, "ScholarGate" if product_type_hint != "TRIVIA" else "NaijaPrizeGate", outcome="verified_pending")}
                </body></html>
            """, status_code=200)

        if verify_status in ("failed", "expired"):
            logger.info(
                "↩️ Redirect failed target chosen | tx_ref=%s | product_type=%s | failed_url=%s",
                tx_ref,
                product_type_hint,
                failed_url,
            )

            return HTMLResponse(f"""
                <html><body style="font-family: Arial, sans-serif; text-align:center; padding:40px;">
                <h2 style="color:red;">❌ Payment Failed</h2>
                <p>Transaction Reference: <b>{safe_tx_ref}</b></p>
                {_telegram_return_html(failed_url, "ScholarGate" if product_type_hint != "TRIVIA" else "NaijaPrizeGate", outcome="failed")}
                </body></html>
            """, status_code=200)

        return HTMLResponse(f"""
            <html><head><meta charset="utf-8"><title>Verifying Payment</title></head>
            <body style="font-family: Arial, sans-serif; text-align:center; padding:40px;">
              <h2>⏳ Verifying your payment...</h2>
              <div style="margin:20px auto;height:40px;width:40px;border:5px solid #ccc;border-top-color:#4CAF50;border-radius:50%;animation:spin 1s linear infinite;"></div>
              <p>Please wait — we are checking the payment status. This page will auto-refresh.</p>
              <script>setTimeout(() => location.reload(), 4000);</script>
              <style>@keyframes spin {{ to {{ transform: rotate(360deg); }} }}</style>
            </body></html>
        """, status_code=200)

    except Exception as e:
        await session.rollback()
        logger.exception("❌ Unexpected error in /flw/redirect for %s: %s", tx_ref, e)
        return HTMLResponse(f"""
            <html><body style="font-family: Arial,sans-serif; text-align:center;">
            <h2 style="color:red;">❌ Payment processing error</h2>
            <p>Transaction Reference: <b>{safe_tx_ref}</b></p>
            <p>We could not confirm your payment status because of a processing error. Please contact support with your transaction reference. Do not make another payment until the status is confirmed.</p>
            {_telegram_return_link(_telegram_bot_home_url(product_type_hint), "NaijaPrizeGate" if product_type_hint == "TRIVIA" else "ScholarGate")}
            </body></html>
        """, status_code=200)


@router.get("/flw/redirect/status")
async def flutterwave_redirect_status(
    tx_ref: str,
    session: AsyncSession = Depends(get_session),
):
    safe_tx_ref = html.escape(tx_ref)
    product_type_hint = _product_type_from_tx_ref(tx_ref)
    success_url = _success_url(tx_ref, product_type_hint)
    failed_url = _failed_url(tx_ref, product_type_hint)

    try:
        verified = await verify_payment(tx_ref)
        verify_status = normalize_flw_status(verified.get("status"))

        if verify_status == "successful":
            product_type, info = await _finalize_from_verified_data(
                session,
                tx_ref=tx_ref,
                verified=verified,
            )
            await session.commit()

            referral_notifications = session.info.pop(
                "referral_reward_notifications",
                [],
            )

            await _send_referral_reward_notifications(
                session,
                referral_notifications,
            )

            subject_code = str((verified.get("meta") or {}).get("subject_code") or "").strip().lower()
            success_url = _success_url(tx_ref, product_type, subject_code)
            failed_url = _failed_url(tx_ref, product_type, subject_code)

            logger.info(
                "↩️ Redirect status target chosen | tx_ref=%s | product_type=%s | success_url=%s",
                tx_ref,
                product_type,
                success_url,
            )

            if info.get("status") == "successful":
                if product_type == "JAMBMOCKSUBJECT":
                    mock_sessions = int(info.get("mock_sessions") or 0)
                    return JSONResponse({
                        "done": True,
                        "html": f"""
                        <h2 style="color:green;">✅ Mock UTME \\(By Subject\\) Payment Successful</h2>
                        <p>Transaction Reference: <b>{safe_tx_ref}</b></p>
                        <p>🎟 You’ve been credited with <b>{mock_sessions} mock session{'s' if mock_sessions != 1 else ''}</b>.</p>
                        {_telegram_return_html(success_url, "ScholarGate" if product_type != "TRIVIA" else "NaijaPrizeGate")}
                        """
                    })

                if product_type == "MOCKJAMB":
                    return JSONResponse({
                        "done": True,
                        "html": f"""
                        <h2 style="color:green;">✅ Mock JAMB / UTME Payment Successful</h2>
                        <p>Transaction Reference: <b>{safe_tx_ref}</b></p>
                        <p>📝 Your Mock JAMB / UTME access has been activated.</p>
                        {_telegram_return_html(success_url, "ScholarGate" if product_type != "TRIVIA" else "NaijaPrizeGate")}
                        """
                    })

                if product_type == "MOCKWAEC":
                    return JSONResponse({
                        "done": True,
                        "html": f"""
                        <h2 style="color:green;">✅ Mock WAEC / NECO Payment Successful</h2>
                        <p>Transaction Reference: <b>{safe_tx_ref}</b></p>
                        <p>📝 Your Mock WAEC / NECO access has been activated.</p>
                        {_telegram_return_html(success_url, "ScholarGate" if product_type != "TRIVIA" else "NaijaPrizeGate")}
                        """
                    })

                if product_type == "JAMB":
                    credits = int(info.get("credits") or 0)
                    return JSONResponse({
                        "done": True,
                        "html": f"""
                        <h2 style="color:green;">✅ JAMB Payment Successful</h2>
                        <p>Transaction Reference: <b>{safe_tx_ref}</b></p>
                        <p>📚 You’ve been credited with <b>{credits} JAMB question credits</b>.</p>
                        {_telegram_return_html(success_url, "ScholarGate" if product_type != "TRIVIA" else "NaijaPrizeGate")}
                        """
                    })

                if product_type == "WAEC":
                    credits = int(info.get("credits") or 0)
                    return JSONResponse({
                        "done": True,
                        "html": f"""
                        <h2 style="color:green;">✅ WAEC Payment Successful</h2>
                        <p>Transaction Reference: <b>{safe_tx_ref}</b></p>
                        <p>📚 You’ve been credited with <b>{credits} WAEC question credits</b>.</p>
                        {_telegram_return_html(success_url, "ScholarGate" if product_type != "TRIVIA" else "NaijaPrizeGate")}
                        """
                    })

                if product_type in {"UNIVERSITY", "UNIVERSITYMOCKCOURSE"}:
                    credits = int(info.get("credits") or 0)
                    mock_sessions = int(info.get("mock_sessions") or 0)
                    benefit_text = (
                        f"{mock_sessions} university mock session{'s' if mock_sessions != 1 else ''}"
                        if mock_sessions > 0
                        else f"{credits} university question credits"
                    )
                    return JSONResponse({
                        "done": True,
                        "html": f"""
                        <h2 style="color:green;">University Payment Successful</h2>
                        <p>Transaction Reference: <b>{safe_tx_ref}</b></p>
                        <p>You have been credited with <b>{benefit_text}</b>.</p>
                        {_telegram_return_html(success_url, "ScholarGate")}
                        """
                    })

                tries = int(info.get("tries") or 0)
                return JSONResponse({
                    "done": True,
                    "html": f"""
                    <h2 style="color:green;">✅ Payment Successful</h2>
                    <p>Transaction Reference: <b>{safe_tx_ref}</b></p>
                    <p>🎁 You’ve been credited with <b>{tries} spin{'s' if tries > 1 else ''}</b>! 🎉</p>
                    {_telegram_return_html(success_url, "ScholarGate" if product_type != "TRIVIA" else "NaijaPrizeGate")}
                    """
                })

            return JSONResponse({
                "done": True,
                "html": f"""
                <h2 style="color:red;">❌ Payment Processing Error</h2>
                <p>Transaction Reference: <b>{safe_tx_ref}</b></p>
                {_telegram_return_html(None, "ScholarGate" if product_type_hint != "TRIVIA" else "NaijaPrizeGate", outcome="verified_pending")}
                """
            })

        if verify_status in ("failed", "expired"):
            logger.info(
                "↩️ Redirect status failed target chosen | tx_ref=%s | product_type=%s | failed_url=%s",
                tx_ref,
                product_type_hint,
                failed_url,
            )

            return JSONResponse({
                "done": True,
                "html": f"""
                <h2 style="color:red;">❌ Payment Failed</h2>
                <p>Transaction Reference: <b>{safe_tx_ref}</b></p>
                {_telegram_return_html(failed_url, "ScholarGate" if product_type_hint != "TRIVIA" else "NaijaPrizeGate", outcome="failed")}
                """
            })

        return JSONResponse({
            "done": False,
            "html": f"""
            <h2 style="color:orange;">⏳ Payment Pending</h2>
            <p>Transaction Reference: <b>{safe_tx_ref}</b></p>
            <p>⚠️ Your payment is still being processed.</p>
            <div class="spinner" style="margin:20px auto;height:40px;width:40px;border:5px solid #ccc;border-top-color:#f39c12;border-radius:50%;animation:spin 1s linear infinite;"></div>
            <style>@keyframes spin {{ to {{ transform: rotate(360deg); }} }}</style>
            """
        })

    except Exception as e:
        await session.rollback()
        logger.exception("❌ Unexpected error in /flw/redirect/status for %s: %s", tx_ref, e)
        return JSONResponse({
            "done": True,
            "html": f"""
            <h2 style="color:red;">❌ Payment processing error</h2>
            <p>Transaction Reference: <b>{safe_tx_ref}</b></p>
            <p>We could not confirm your payment status because of an error while checking the transaction. Please contact support with your transaction reference. Do not make another payment until the status is confirmed.</p>
            {_telegram_return_link(_telegram_bot_home_url(product_type_hint), "NaijaPrizeGate" if product_type_hint == "TRIVIA" else "ScholarGate")}
            """
        })


