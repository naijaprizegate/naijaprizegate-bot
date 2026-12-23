# =======================================================
# services/flutterwave_client.py
# ========================================================
import os
import hmac
import base64
import hashlib
import uuid
import logging
import time
from typing import Any, Optional
from decimal import Decimal, InvalidOperation

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger("flutterwave_client")
logger.setLevel(logging.INFO)

# =======================================================
# Flutterwave configuration
# =======================================================

# v4 sandbox API
FLW_V4_BASE_URL = os.getenv(
    "FLW_V4_BASE_URL",
    "https://developersandbox-api.flutterwave.com",
)

# v4 OAuth credentials
FLW_CLIENT_ID = os.getenv("FLW_CLIENT_ID")
FLW_CLIENT_SECRET = os.getenv("FLW_CLIENT_SECRET")

# Existing v3 configuration retained temporarily.
# We are migrating the client in controlled stages.
FLW_BASE_URL = os.getenv(
    "FLW_BASE_URL",
    "https://api.flutterwave.com/v3",
)

FLW_SECRET_KEY = os.getenv("FLW_SECRET_KEY")
FLW_SECRET_HASH = os.getenv("FLW_SECRET_HASH")

WEBHOOK_REDIRECT_URL = os.getenv(
    "WEBHOOK_REDIRECT_URL",
    "https://naijaprizegate-bot.fly.dev/flw/redirect",
)

# =======================================================
# Flutterwave v4 OAuth token cache
# =======================================================

_flw_v4_access_token: str | None = None
_flw_v4_token_expires_at: float = 0.0


async def get_flutterwave_v4_access_token() -> str:
    """
    Obtain a Flutterwave v4 OAuth access token.

    Tokens are cached and refreshed when they are close to expiry.

    This function ONLY authenticates with Flutterwave.
    It does not initiate payments or transfers.
    """

    global _flw_v4_access_token
    global _flw_v4_token_expires_at

    if not FLW_CLIENT_ID:
        raise RuntimeError(
            "Missing FLW_CLIENT_ID"
        )

    if not FLW_CLIENT_SECRET:
        raise RuntimeError(
            "Missing FLW_CLIENT_SECRET"
        )

    # Refresh one minute before expiry.
    if (
        _flw_v4_access_token
        and time.time() < (_flw_v4_token_expires_at - 60)
    ):
        return _flw_v4_access_token

    token_url = (
        "https://idp.flutterwave.com/"
        "realms/flutterwave/"
        "protocol/openid-connect/token"
    )

    payload = {
        "client_id": FLW_CLIENT_ID,
        "client_secret": FLW_CLIENT_SECRET,
        "grant_type": "client_credentials",
    }

    headers = {
        "Content-Type": (
            "application/x-www-form-urlencoded"
        ),
    }

    timeout = httpx.Timeout(
        connect=10.0,
        read=20.0,
        write=20.0,
        pool=20.0,
    )

    try:
        async with httpx.AsyncClient(
            timeout=timeout
        ) as client:
            response = await client.post(
                token_url,
                data=payload,
                headers=headers,
            )

        response.raise_for_status()
        data = response.json()

    except httpx.ReadTimeout:
        logger.exception(
            "Flutterwave v4 OAuth token request timed out"
        )
        raise RuntimeError(
            "Flutterwave v4 authentication timed out."
        )

    except httpx.HTTPStatusError as exc:
        body = exc.response.text[:1000]

        logger.error(
            "Flutterwave v4 OAuth HTTP error | "
            "status=%s | body=%s",
            exc.response.status_code,
            body,
        )

        raise RuntimeError(
            "Flutterwave v4 authentication failed: "
            f"{body}"
        )

    except Exception as exc:
        logger.exception(
            "Flutterwave v4 OAuth request failed"
        )
        raise RuntimeError(
            "Flutterwave v4 authentication failed: "
            f"{exc}"
        )

    access_token = data.get("access_token")
    expires_in = data.get("expires_in")

    if not access_token:
        logger.error(
            "Flutterwave v4 OAuth response did not "
            "contain an access token | response=%s",
            str(data)[:500],
        )
        raise RuntimeError(
            "Flutterwave v4 authentication response "
            "did not contain an access token."
        )

    try:
        expires_in_seconds = int(expires_in or 600)
    except (TypeError, ValueError):
        expires_in_seconds = 600

    _flw_v4_access_token = str(access_token)
    _flw_v4_token_expires_at = (
        time.time() + expires_in_seconds
    )

    logger.info(
        "Flutterwave v4 OAuth authentication successful | "
        "expires_in=%s",
        expires_in_seconds,
    )

    return _flw_v4_access_token


TRIVIA_ALLOWED_PACKAGES = {50, 500, 1000, 40000}
JAMB_ALLOWED_PACKAGES = {100, 200, 300, 400}
WAEC_ALLOWED_PACKAGES = {100, 200, 300, 400}
MOCKJAMB_ALLOWED_PACKAGES = {100}
MOCKWAEC_ALLOWED_PACKAGES = {100}
JAMBMOCKSUBJECT_ALLOWED_PACKAGES = {100, 200, 300, 400, 500}
WAECMOCKSUBJECT_ALLOWED_PACKAGES = {100, 200, 300, 400, 500}
UNIVERSITY_ALLOWED_PACKAGES = {100, 200, 300, 400}
UNIVERSITYMOCKCOURSE_ALLOWED_PACKAGES = {100, 200, 300, 400, 500}

PRICE_TO_TRIES = {
    50: 1,
    500: 15,
    1000: 35,
    40000: 1400,
}

JAMB_PRICE_TO_CREDITS = {
    100: 50,
    200: 100,
    300: 150,
    400: 200,
}


def calculate_tries(amount: int) -> int:
    if not isinstance(amount, int) or amount <= 0:
        return 0
    if amount in PRICE_TO_TRIES:
        return PRICE_TO_TRIES[amount]
    return max(1, amount // 100)


def calculate_jamb_credits(amount: int) -> int:
    if not isinstance(amount, int) or amount <= 0:
        return 0
    return JAMB_PRICE_TO_CREDITS.get(amount, 0)

def calculate_waec_credits(amount: int) -> int:
    return calculate_jamb_credits(amount)

def normalize_flw_status(raw_status: Optional[str]) -> str:
    status = (raw_status or "").lower().strip()

    if status in ("successful", "success", "completed"):
        return "successful"
    if status in ("failed",):
        return "failed"
    if status in ("expired", "cancelled", "canceled"):
        return "expired"
    if status in ("not_found",):
        return "not_found"
    if status in ("error",):
        return "error"
    if not status:
        return "pending"
    return status


def validate_flutterwave_webhook(headers: dict, raw_body: str) -> bool:
    if not FLW_SECRET_HASH:
        logger.warning(
            "⚠️ FLW_SECRET_HASH is not set in environment"
        )
        return False

    # Normalize header names so this works regardless of
    # how the web framework represents them.
    normalized_headers = {
        str(k).lower(): str(v)
        for k, v in (headers or {}).items()
    }

    # ------------------------------------------------------------
    # CURRENT FLUTTERWAVE WEBHOOK SIGNATURE
    # ------------------------------------------------------------
    flutterwave_signature = normalized_headers.get(
        "flutterwave-signature"
    )

    if flutterwave_signature:
        expected_signature = base64.b64encode(
            hmac.new(
                FLW_SECRET_HASH.encode("utf-8"),
                raw_body.encode("utf-8"),
                hashlib.sha256,
            ).digest()
        ).decode("utf-8")

        return hmac.compare_digest(
            flutterwave_signature,
            expected_signature,
        )

    # ------------------------------------------------------------
    # LEGACY FLUTTERWAVE VERIF-HASH
    #
    # Keep this for compatibility with existing webhooks.
    # ------------------------------------------------------------
    verif_hash = normalized_headers.get("verif-hash")

    if verif_hash:
        return hmac.compare_digest(
            verif_hash,
            FLW_SECRET_HASH,
        )

    logger.warning(
        "⚠️ Flutterwave webhook missing "
        "flutterwave-signature/verif-hash header"
    )

    return False

def build_tx_ref(product_type: str) -> str:
    prefix = product_type.upper().strip()
    return f"{prefix}-{uuid.uuid4().hex[:12].upper()}"


async def create_checkout(
    *,
    session: AsyncSession | None = None,
    user_id: int,
    amount: int,
    username: str | None = None,
    email: str | None = None,
    tx_ref: str | None = None,
    meta: dict | None = None,
    product_type: str = "TRIVIA",
) -> str | None:
    """
    Shared checkout creator.
    DB inserts for pending rows should be done by the product-specific service
    before calling this.
    """
    del session  # reserved for compatibility with your old signature

    if not FLW_SECRET_KEY:
        logger.error("❌ Missing FLW_SECRET_KEY in environment")
        return None

    if not WEBHOOK_REDIRECT_URL.startswith("https://"):
        logger.error("❌ WEBHOOK_REDIRECT_URL must be https: %s", WEBHOOK_REDIRECT_URL)
        return None

    product_type = product_type.upper().strip()
    amount = int(amount)

    if product_type == "TRIVIA" and amount not in TRIVIA_ALLOWED_PACKAGES:
        logger.warning("🚫 Invalid TRIVIA amount=%s user_id=%s", amount, user_id)
        return None

    if product_type == "JAMB" and amount not in JAMB_ALLOWED_PACKAGES:
        logger.warning("🚫 Invalid JAMB amount=%s user_id=%s", amount, user_id)
        return None

    if product_type == "WAEC" and amount not in WAEC_ALLOWED_PACKAGES:
        logger.warning("🚫 Invalid WAEC amount=%s user_id=%s", amount, user_id)
        return None

    if product_type == "MOCKJAMB" and amount not in MOCKJAMB_ALLOWED_PACKAGES:
        logger.warning("🚫 Invalid MOCKJAMB amount=%s user_id=%s", amount, user_id)
        return None

    if product_type == "MOCKWAEC" and amount not in MOCKWAEC_ALLOWED_PACKAGES:
        logger.warning("🚫 Invalid MOCKWAEC amount=%s user_id=%s", amount, user_id)
        return None

    if product_type == "JAMBMOCKSUBJECT" and amount not in JAMBMOCKSUBJECT_ALLOWED_PACKAGES:
        logger.warning("🚫 Invalid JAMBMOCKSUBJECT amount=%s user_id=%s", amount, user_id)
        return None

    if product_type == "WAECMOCKSUBJECT" and amount not in WAECMOCKSUBJECT_ALLOWED_PACKAGES:
        logger.warning("🚫 Invalid WAECMOCKSUBJECT amount=%s user_id=%s", amount, user_id)
        return None

    if product_type == "UNIVERSITY" and amount not in UNIVERSITY_ALLOWED_PACKAGES:
        logger.warning("Invalid UNIVERSITY amount=%s user_id=%s", amount, user_id)
        return None

    if product_type == "UNIVERSITYMOCKCOURSE" and amount not in UNIVERSITYMOCKCOURSE_ALLOWED_PACKAGES:
        logger.warning("Invalid UNIVERSITYMOCKCOURSE amount=%s user_id=%s", amount, user_id)
        return None

    if product_type not in {
        "TRIVIA",
        "JAMB",
        "WAEC",
        "MOCKJAMB",
        "MOCKWAEC",
        "JAMBMOCKSUBJECT",
        "WAECMOCKSUBJECT",
        "UNIVERSITY",
        "UNIVERSITYMOCKCOURSE",
    }:
        logger.warning("🚫 Unknown product_type=%s user_id=%s", product_type, user_id)
        return None

    return await create_flutterwave_checkout_link(
        tg_id=user_id,
        amount=amount,
        username=username,
        email=email,
        tx_ref=tx_ref or build_tx_ref(product_type),
        meta=meta or {},
        product_type=product_type,
    )


async def create_flutterwave_checkout_link(
    *,
    tg_id: int,
    amount: int,
    username: str | None = None,
    email: str | None = None,
    tx_ref: str,
    meta: dict | None = None,
    product_type: str,
) -> str | None:
    """
    Only talks to Flutterwave. No DB writes here.
    """
    if not FLW_SECRET_KEY:
        logger.error("❌ Missing FLW_SECRET_KEY")
        return None

    redirect_url = f"{WEBHOOK_REDIRECT_URL}?tx_ref={tx_ref}"

    payload = {
        "tx_ref": tx_ref,
        "amount": amount,
        "currency": "NGN",
        "redirect_url": redirect_url,
        "payment_options": "card,banktransfer,ussd",
        "customer": {
            "email": email or f"user{tg_id}@naijaprizegate.local",
            "name": username or f"TG-{tg_id}",
        },
        "customizations": {
            "title": ("NaijaPrizeGate" if product_type.upper().strip() == "TRIVIA" else "ScholarGate"),
            "description": f"{product_type} purchase",
            "logo": "",
        },
        "meta": {
            **(meta or {}),
            "tg_id": str(tg_id),
            "username": username or "",
            "product_type": product_type,
        },
    }

    headers = {
        "Authorization": f"Bearer {FLW_SECRET_KEY}",
        "Content-Type": "application/json",
    }

    timeout = httpx.Timeout(connect=10.0, read=30.0, write=30.0, pool=30.0)

    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.post(
                f"{FLW_BASE_URL}/payments",
                json=payload,
                headers=headers,
            )
            resp.raise_for_status()
            data = resp.json()
    except httpx.ReadTimeout:
        logger.exception(
            "❌ Flutterwave checkout request timed out | product_type=%s | tx_ref=%s",
            product_type,
            tx_ref,
        )
        return None
    except Exception:
        logger.exception(
            "❌ Flutterwave checkout request failed | product_type=%s | tx_ref=%s",
            product_type,
            tx_ref,
        )
        return None

    payment_link = (((data or {}).get("data") or {}).get("link") or "").strip()
    if not payment_link:
        logger.error(
            "❌ Flutterwave checkout response missing link | product_type=%s | tx_ref=%s | body=%s",
            product_type,
            tx_ref,
            str(data)[:500],
        )
        return None

    logger.info(
        "🟢 Flutterwave checkout created | product_type=%s | tx_ref=%s | redirect_url=%s",
        product_type,
        tx_ref,
        redirect_url,
    )
    return payment_link


async def verify_payment(tx_ref: str) -> dict[str, Any]:
    """
    Verify a Flutterwave transaction directly by its
    merchant transaction reference.

    This function verifies payment details only.
    It does not credit users or update payment records.

    Returns:
        status
        amount (Decimal)
        tx_ref (actual reference returned by Flutterwave)
        flw_tx_id
        currency
        meta
    """

    requested_tx_ref = str(tx_ref or "").strip()

    if not requested_tx_ref:
        return {
            "status": "invalid",
            "tx_ref": "",
            "error": "Missing transaction reference",
        }

    if not FLW_SECRET_KEY:
        return {
            "status": "error",
            "tx_ref": requested_tx_ref,
            "error": "missing FLW_SECRET_KEY",
        }

    headers = {
        "Authorization": f"Bearer {FLW_SECRET_KEY}",
    }

    timeout = httpx.Timeout(
        connect=10.0,
        read=20.0,
        write=20.0,
        pool=20.0,
    )

    try:
        verify_url = (
            f"{FLW_BASE_URL}/transactions/verify_by_reference"
        )

        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.get(
                verify_url,
                params={"tx_ref": requested_tx_ref},
                headers=headers,
            )

            response.raise_for_status()
            fw_response = response.json()


    except httpx.HTTPStatusError as exc:
        response_body = (exc.response.text or "").strip()[:1000]

        logger.error(
            "Flutterwave verification HTTP error | "
            "tx_ref=%s | status=%s | response=%s",
            requested_tx_ref,
            exc.response.status_code,
            response_body,
        )

        return {
            "status": "error",
            "tx_ref": requested_tx_ref,
            "http_status": exc.response.status_code,
            "error": response_body or str(exc),
            "response_body": response_body,
        }


    except Exception as exc:
        logger.exception(
            "Flutterwave verification failed | tx_ref=%s",
            requested_tx_ref,
        )

        return {
            "status": "error",
            "tx_ref": requested_tx_ref,
            "error": str(exc),
        }

    if str(fw_response.get("status") or "").lower() != "success":
        return {
            "status": "error",
            "tx_ref": requested_tx_ref,
            "error": fw_response.get("message")
            or "Flutterwave verification was unsuccessful",
        }

    tx_data = fw_response.get("data") or {}

    if not isinstance(tx_data, dict) or not tx_data:
        return {
            "status": "not_found",
            "tx_ref": requested_tx_ref,
        }

    actual_tx_ref = str(
        tx_data.get("tx_ref") or ""
    ).strip()

    if actual_tx_ref != requested_tx_ref:
        logger.error(
            "Flutterwave reference mismatch | requested=%s | returned=%s",
            requested_tx_ref,
            actual_tx_ref,
        )

        return {
            "status": "invalid",
            "tx_ref": actual_tx_ref,
            "requested_tx_ref": requested_tx_ref,
            "error": "Flutterwave transaction reference mismatch",
        }

    transaction_id = tx_data.get("id")

    if transaction_id is None or not str(transaction_id).strip():
        return {
            "status": "invalid",
            "tx_ref": actual_tx_ref,
            "error": "Missing Flutterwave transaction ID",
        }

    try:
        amount = Decimal(str(tx_data.get("amount")))

        if not amount.is_finite() or amount <= 0:
            raise InvalidOperation("Invalid transaction amount")

    except (InvalidOperation, TypeError, ValueError):
        return {
            "status": "invalid",
            "tx_ref": actual_tx_ref,
            "flw_tx_id": transaction_id,
            "error": "Invalid Flutterwave transaction amount",
        }

    currency = str(
        tx_data.get("currency") or ""
    ).strip().upper()

    if not currency:
        return {
            "status": "invalid",
            "tx_ref": actual_tx_ref,
            "flw_tx_id": transaction_id,
            "amount": amount,
            "error": "Missing Flutterwave transaction currency",
        }

    return {
        "status": normalize_flw_status(tx_data.get("status")),
        "amount": amount,
        "tx_ref": actual_tx_ref,
        "flw_tx_id": transaction_id,
        "currency": currency,
        "meta": tx_data.get("meta") or {},
    }


# =======================================================
# Bank Transfer / Payout
# Current Flutterwave API
# =======================================================


FLW_OAUTH_URL = (
    "https://idp.flutterwave.com/realms/flutterwave/"
    "protocol/openid-connect/token"
)


async def _get_flutterwave_access_token() -> dict[str, Any]:
    """
    Obtains a Flutterwave OAuth2 access token.

    This is used by the current Flutterwave transfer API.
    Provider-level function only.
    """

    client_id = os.getenv("FLW_CLIENT_ID")
    client_secret = os.getenv("FLW_CLIENT_SECRET")

    if not client_id:
        logger.error("Missing FLW_CLIENT_ID")
        return {
            "success": False,
            "status": "error",
            "error": "missing FLW_CLIENT_ID",
        }

    if not client_secret:
        logger.error("Missing FLW_CLIENT_SECRET")
        return {
            "success": False,
            "status": "error",
            "error": "missing FLW_CLIENT_SECRET",
        }

    timeout = httpx.Timeout(
        connect=10.0,
        read=20.0,
        write=20.0,
        pool=20.0,
    )

    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.post(
                FLW_OAUTH_URL,
                data={
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "grant_type": "client_credentials",
                },
                headers={
                    "Content-Type": (
                        "application/x-www-form-urlencoded"
                    ),
                },
            )

        response.raise_for_status()
        data = response.json()

    except httpx.ReadTimeout:
        logger.exception(
            "Flutterwave OAuth token request timed out"
        )
        return {
            "success": False,
            "status": "timeout",
            "error": (
                "Flutterwave OAuth token request timed out."
            ),
        }

    except httpx.HTTPStatusError as exc:
        body = exc.response.text[:1000]

        logger.error(
            "Flutterwave OAuth HTTP error | "
            "status=%s | body=%s",
            exc.response.status_code,
            body,
        )

        return {
            "success": False,
            "status": "http_error",
            "http_status": exc.response.status_code,
            "error": body,
        }

    except Exception as exc:
        logger.exception(
            "Flutterwave OAuth request failed"
        )
        return {
            "success": False,
            "status": "error",
            "error": str(exc),
        }

    access_token = data.get("access_token")

    if not access_token:
        logger.error(
            "Flutterwave OAuth response did not contain "
            "an access token"
        )
        return {
            "success": False,
            "status": "error",
            "error": (
                "Flutterwave OAuth response did not "
                "contain an access token."
            ),
            "raw": data,
        }

    return {
        "success": True,
        "status": "successful",
        "access_token": access_token,
        "expires_in": data.get("expires_in"),
    }


async def create_bank_transfer(
    *,
    account_bank: str,
    account_number: str,
    amount: int,
    beneficiary_name: str,
    reference: str,
    narration: str,
    callback_url: str | None = None,
    meta: dict | None = None,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    """
    Initiates a NGN bank transfer through Flutterwave V4.

    Provider-level function only:
    - No database writes.
    - Does not mark any withdrawal as completed.
    - Returns a normalized response.

    The caller is responsible for deciding what the
    provider response means for the Finance workflow.
    """

    if not account_bank:
        return {
            "success": False,
            "status": "error",
            "error": "missing account_bank",
        }

    if not account_number:
        return {
            "success": False,
            "status": "error",
            "error": "missing account_number",
        }

    if amount <= 0:
        return {
            "success": False,
            "status": "error",
            "error": "invalid amount",
        }

    if not beneficiary_name:
        return {
            "success": False,
            "status": "error",
            "error": "missing beneficiary_name",
        }

    if not reference:
        return {
            "success": False,
            "status": "error",
            "error": "missing reference",
        }

    if not idempotency_key:
        return {
            "success": False,
            "status": "error",
            "error": "missing idempotency_key",
        }

    if not FLW_CLIENT_ID:
        logger.error("Missing FLW_CLIENT_ID")
        return {
            "success": False,
            "status": "error",
            "error": "missing FLW_CLIENT_ID",
        }

    if not FLW_CLIENT_SECRET:
        logger.error("Missing FLW_CLIENT_SECRET")
        return {
            "success": False,
            "status": "error",
            "error": "missing FLW_CLIENT_SECRET",
        }

    # ----------------------------------------------------------
    # Obtain a V4 access token.
    #
    # get_flutterwave_v4_access_token() returns the token string
    # directly and raises RuntimeError if authentication fails.
    # -----------------------------------------------------------
    try:
        access_token = await get_flutterwave_v4_access_token()
    except RuntimeError as exc:
        logger.error(
            "Flutterwave V4 authentication failed | "
            "reference=%s | error=%s",
            reference,
            exc,
        )
        return {
            "success": False,
            "status": "authentication_error",
            "reference": reference,
            "error": str(exc),
        }
    except Exception as exc:
        logger.exception(
            "Flutterwave V4 authentication unexpectedly failed | "
            "reference=%s",
            reference,
        )
        return {
            "success": False,
            "status": "authentication_error",
            "reference": reference,
            "error": str(exc),
        }

    if not access_token:
        return {
            "success": False,
            "status": "authentication_error",
            "reference": reference,
            "error": (
                "Flutterwave V4 authentication returned "
                "an empty access token."
            ),
        }

    payload = {
        "action": "instant",
        "type": "bank",
        "reference": reference,
        "narration": narration[:180],
        "payment_instruction": {
            "amount": {
                "value": int(amount),
                "applies_to": "destination_currency",
            },
            "source_currency": "NGN",
            "destination_currency": "NGN",
            "recipient": {
                "bank": {
                    "code": str(account_bank),
                    "account_number": str(account_number),
                },
            },
        },
    }

    if callback_url:
        payload["callback_url"] = callback_url

    if meta:
        payload["meta"] = meta

    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
        "X-Trace-Id": uuid.uuid4().hex,
        "X-Idempotency-Key": str(idempotency_key),
    }

    timeout = httpx.Timeout(
        connect=10.0,
        read=30.0,
        write=30.0,
        pool=30.0,
    )

    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.post(
                f"{FLW_V4_BASE_URL}/direct-transfers",
                json=payload,
                headers=headers,
            )

        response.raise_for_status()
        data = response.json()

    except httpx.ReadTimeout:
        logger.exception(
            "Flutterwave V4 transfer timed out | reference=%s",
            reference,
        )
        return {
            "success": False,
            "status": "timeout",
            "reference": reference,
            "error": "Flutterwave V4 transfer request timed out.",
        }

    except httpx.HTTPStatusError as exc:
        body = exc.response.text[:1000]

        logger.error(
            "Flutterwave V4 transfer HTTP error | "
            "reference=%s | status=%s | body=%s",
            reference,
            exc.response.status_code,
            body,
        )

        return {
            "success": False,
            "status": "http_error",
            "reference": reference,
            "http_status": exc.response.status_code,
            "error": body,
        }

    except Exception as exc:
        logger.exception(
            "Flutterwave V4 transfer request failed | reference=%s",
            reference,
        )

        return {
            "success": False,
            "status": "error",
            "reference": reference,
            "error": str(exc),
        }

    transfer_data = data.get("data") or {}

    provider_status = normalize_flw_status(
        transfer_data.get("status")
    )

    provider_reference = (
        transfer_data.get("reference")
        or reference
    )

    transfer_id = transfer_data.get("id")

    provider_success = (
        str(data.get("status") or "").lower() == "success"
    )

    logger.info(
        "Flutterwave V4 transfer response | "
        "reference=%s | transfer_id=%s | status=%s",
        reference,
        transfer_id,
        provider_status,
    )

    return {
        "success": provider_success,
        "status": provider_status,
        "reference": provider_reference,
        "transfer_id": transfer_id,
        "message": data.get("message"),
        "raw": data,
    }


async def get_bank_transfer(
    *,
    transfer_id: str,
) -> dict[str, Any]:
    """
    Retrieves a Flutterwave transfer by provider transfer ID.

    Provider-level function only.
    Does not modify Finance records.
    """

    if not transfer_id:
        return {
            "success": False,
            "status": "error",
            "error": "missing transfer_id",
        }

    try:
        access_token = await get_flutterwave_v4_access_token()
    except RuntimeError as exc:
        logger.error(
            "Flutterwave V4 authentication failed | "
            "transfer_id=%s | error=%s",
            transfer_id,
            exc,
        )
        return {
            "success": False,
            "status": "authentication_error",
            "transfer_id": transfer_id,
            "error": str(exc),
        }
    except Exception as exc:
        logger.exception(
            "Flutterwave V4 authentication unexpectedly failed | "
            "transfer_id=%s",
            transfer_id,
        )
        return {
            "success": False,
            "status": "authentication_error",
            "transfer_id": transfer_id,
            "error": str(exc),
        }

    if not access_token:
        return {
            "success": False,
            "status": "authentication_error",
            "transfer_id": transfer_id,
            "error": "Flutterwave V4 authentication returned an empty access token.",
        }

    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
        "X-Trace-Id": uuid.uuid4().hex,
    }

    timeout = httpx.Timeout(
        connect=10.0,
        read=20.0,
        write=20.0,
        pool=20.0,
    )

    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.get(
                f"{FLW_V4_BASE_URL}/transfers/{transfer_id}",
                headers=headers,
            )

        response.raise_for_status()
        data = response.json()

    except httpx.ReadTimeout:
        logger.exception(
            "Flutterwave transfer lookup timed out | "
            "transfer_id=%s",
            transfer_id,
        )

        return {
            "success": False,
            "status": "timeout",
            "transfer_id": transfer_id,
            "error": (
                "Flutterwave transfer lookup timed out."
            ),
        }

    except httpx.HTTPStatusError as exc:
        body = exc.response.text[:1000]

        logger.error(
            "Flutterwave transfer lookup HTTP error | "
            "transfer_id=%s | status=%s | body=%s",
            transfer_id,
            exc.response.status_code,
            body,
        )

        return {
            "success": False,
            "status": "http_error",
            "transfer_id": transfer_id,
            "http_status": exc.response.status_code,
            "error": body,
        }

    except Exception as exc:
        logger.exception(
            "Flutterwave transfer lookup failed | "
            "transfer_id=%s",
            transfer_id,
        )

        return {
            "success": False,
            "status": "error",
            "transfer_id": transfer_id,
            "error": str(exc),
        }

    transfer_data = data.get("data") or {}

    provider_status = normalize_flw_status(
        transfer_data.get("status")
    )

    return {
        "success": (
            str(data.get("status") or "").lower()
            == "success"
        ),
        "status": provider_status,
        "transfer_id": (
            transfer_data.get("id")
            or transfer_id
        ),
        "reference": transfer_data.get("reference"),
        "amount": transfer_data.get("amount"),
        "currency": (
            transfer_data.get("destination_currency")
            or transfer_data.get("currency")
        ),
        "raw": data,
    }



# =======================================================
# Retry Bank  Transfer
# =======================================================

async def retry_bank_transfer(
    *,
    transfer_id: str,
    idempotency_key: str,
) -> dict[str, Any]:
    """
    Retries a failed Flutterwave V4 bank transfer.

    Provider-level function only:
    - No database writes.
    - Only requests Flutterwave to retry an existing
      failed transfer.
    - Returns a normalized response.
    """

    if not transfer_id:
        return {
            "success": False,
            "status": "error",
            "error": "missing transfer_id",
        }

    if not idempotency_key:
        return {
            "success": False,
            "status": "error",
            "error": "missing idempotency_key",
        }

    if not FLW_CLIENT_ID:
        logger.error("Missing FLW_CLIENT_ID")
        return {
            "success": False,
            "status": "error",
            "error": "missing FLW_CLIENT_ID",
        }

    if not FLW_CLIENT_SECRET:
        logger.error("Missing FLW_CLIENT_SECRET")
        return {
            "success": False,
            "status": "error",
            "error": "missing FLW_CLIENT_SECRET",
        }

    try:
        access_token = await get_flutterwave_v4_access_token()
    except Exception as exc:
        logger.exception(
            "Flutterwave V4 authentication failed during "
            "transfer retry | transfer_id=%s",
            transfer_id,
        )
        return {
            "success": False,
            "status": "authentication_error",
            "transfer_id": transfer_id,
            "error": str(exc),
        }

    if not access_token:
        return {
            "success": False,
            "status": "authentication_error",
            "transfer_id": transfer_id,
            "error": (
                "Flutterwave V4 authentication returned "
                "an empty access token."
            ),
        }

    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
        "X-Trace-Id": uuid.uuid4().hex,
        "X-Idempotency-Key": str(idempotency_key),
    }

    payload = {
        "action": "retry",
    }

    timeout = httpx.Timeout(
        connect=10.0,
        read=30.0,
        write=30.0,
        pool=30.0,
    )

    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.post(
                f"{FLW_V4_BASE_URL}/transfers/{transfer_id}/retries",
                json=payload,
                headers=headers,
            )

        response.raise_for_status()
        data = response.json()

    except httpx.ReadTimeout:
        logger.exception(
            "Flutterwave transfer retry timed out | "
            "transfer_id=%s",
            transfer_id,
        )
        return {
            "success": False,
            "status": "timeout",
            "transfer_id": transfer_id,
            "error": (
                "Flutterwave transfer retry request "
                "timed out."
            ),
        }

    except httpx.HTTPStatusError as exc:
        body = exc.response.text[:1000]

        logger.error(
            "Flutterwave transfer retry HTTP error | "
            "transfer_id=%s | status=%s | body=%s",
            transfer_id,
            exc.response.status_code,
            body,
        )

        return {
            "success": False,
            "status": "http_error",
            "transfer_id": transfer_id,
            "http_status": exc.response.status_code,
            "error": body,
        }

    except Exception as exc:
        logger.exception(
            "Flutterwave transfer retry failed | "
            "transfer_id=%s",
            transfer_id,
        )
        return {
            "success": False,
            "status": "error",
            "transfer_id": transfer_id,
            "error": str(exc),
        }

    retry_data = data.get("data") or {}

    return {
        "success": (
            str(data.get("status") or "").lower()
            == "success"
        ),
        "status": normalize_flw_status(
            retry_data.get("status")
        ),
        "transfer_id": (
            retry_data.get("id")
            or retry_data.get("transfer_id")
        ),
        "reference": retry_data.get("reference"),
        "amount": retry_data.get("amount"),
        "currency": (
            retry_data.get("destination_currency")
            or retry_data.get("currency")
        ),
        "raw": data,
    }


# =======================================================
# Bank List / Account Resolution
# =======================================================

async def get_ng_banks() -> dict[str, Any]:
    """
    Retrieve Flutterwave's Nigerian bank list.

    Provider-level function only:
    - No database writes.
    - Returns Flutterwave's normalized response.
    """

    if not FLW_SECRET_KEY:
        logger.error("❌ Missing FLW_SECRET_KEY")
        return {
            "success": False,
            "status": "error",
            "error": "missing FLW_SECRET_KEY",
        }

    headers = {
        "Authorization": f"Bearer {FLW_SECRET_KEY}",
        "Content-Type": "application/json",
    }

    timeout = httpx.Timeout(
        connect=10.0,
        read=30.0,
        write=30.0,
        pool=30.0,
    )

    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.get(
                f"{FLW_BASE_URL}/banks/NG",
                headers=headers,
            )

        response.raise_for_status()
        data = response.json()

    except httpx.ReadTimeout:
        logger.exception("❌ Flutterwave bank-list request timed out")
        return {
            "success": False,
            "status": "timeout",
            "error": "Flutterwave bank-list request timed out.",
        }

    except httpx.HTTPStatusError as exc:
        body = exc.response.text[:1000]

        logger.error(
            "❌ Flutterwave bank-list HTTP error | "
            "status=%s | body=%s",
            exc.response.status_code,
            body,
        )

        return {
            "success": False,
            "status": "http_error",
            "http_status": exc.response.status_code,
            "error": body,
        }

    except Exception as exc:
        logger.exception(
            "❌ Flutterwave bank-list request failed"
        )

        return {
            "success": False,
            "status": "error",
            "error": str(exc),
        }

    provider_success = (
        str(data.get("status") or "").lower() == "success"
    )

    banks = data.get("data") or []

    logger.info(
        "🟢 Flutterwave Nigerian bank list retrieved | count=%s",
        len(banks),
    )

    return {
        "success": provider_success,
        "status": (
            "successful"
            if provider_success
            else "error"
        ),
        "banks": banks,
        "message": data.get("message"),
        "raw": data,
    }


async def resolve_bank_account(
    *,
    account_bank: str,
    account_number: str,
) -> dict[str, Any]:
    """
    Resolve a Nigerian bank account through Flutterwave v4.

    Provider-level function only:
    - No database writes.
    - Does not create a withdrawal.
    - Does not initiate a transfer.
    - Returns the beneficiary account name supplied by Flutterwave.
    """

    account_bank = str(account_bank or "").strip()
    account_number = str(account_number or "").strip()

    if not account_bank:
        return {
            "success": False,
            "status": "error",
            "error": "missing account_bank",
        }

    if not account_number:
        return {
            "success": False,
            "status": "error",
            "error": "missing account_number",
        }

    try:
        access_token = await get_flutterwave_v4_access_token()
    except Exception as exc:
        logger.exception(
            "Flutterwave v4 authentication failed "
            "during account resolution"
        )

        return {
            "success": False,
            "status": "error",
            "error": str(exc),
        }

    trace_id = (
        "NPG-ACCOUNT-RESOLVE-"
        + uuid.uuid4().hex
    )

    payload = {
        "account": {
            "code": account_bank,
            "number": account_number,
        },
        "currency": "NGN",
    }

    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
        "Accept": "application/json",
        "X-Trace-Id": trace_id,
    }

    timeout = httpx.Timeout(
        connect=10.0,
        read=30.0,
        write=30.0,
        pool=30.0,
    )

    try:
        async with httpx.AsyncClient(
            timeout=timeout
        ) as client:
            response = await client.post(
                f"{FLW_V4_BASE_URL}/banks/account-resolve",
                json=payload,
                headers=headers,
            )

        response.raise_for_status()
        data = response.json()

    except httpx.ReadTimeout:
        logger.exception(
            "Flutterwave v4 account-resolution "
            "request timed out | bank=%s | account=%s",
            account_bank,
            account_number,
        )

        return {
            "success": False,
            "status": "timeout",
            "error": (
                "Flutterwave account verification "
                "timed out."
            ),
        }

    except httpx.HTTPStatusError as exc:
        body = exc.response.text[:1000]

        logger.error(
            "Flutterwave v4 account-resolution HTTP error | "
            "status=%s | body=%s",
            exc.response.status_code,
            body,
        )

        return {
            "success": False,
            "status": "http_error",
            "http_status": exc.response.status_code,
            "error": body,
        }

    except Exception as exc:
        logger.exception(
            "Flutterwave v4 account-resolution "
            "request failed"
        )

        return {
            "success": False,
            "status": "error",
            "error": str(exc),
        }

    provider_success = (
        str(data.get("status") or "").lower()
        == "success"
    )

    account_data = data.get("data") or {}

    account_name = (
        account_data.get("account_name")
        or ""
    ).strip()

    resolved_account_number = (
        account_data.get("account_number")
        or account_number
    )

    resolved_bank_code = (
        account_data.get("bank_code")
        or account_bank
    )

    if not provider_success or not account_name:
        logger.warning(
            "Flutterwave v4 account resolution "
            "unsuccessful | bank=%s | account=%s | "
            "response=%s",
            account_bank,
            account_number,
            str(data)[:500],
        )

        return {
            "success": False,
            "status": "failed",
            "account_name": None,
            "account_number": resolved_account_number,
            "bank_code": resolved_bank_code,
            "message": data.get("message"),
            "raw": data,
        }

    logger.info(
        "Flutterwave v4 account resolved | "
        "bank=%s | account=%s",
        resolved_bank_code,
        resolved_account_number,
    )

    return {
        "success": True,
        "status": "successful",
        "account_name": account_name,
        "account_number": resolved_account_number,
        "bank_code": resolved_bank_code,
        "message": data.get("message"),
        "raw": data,
    }
