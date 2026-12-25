# =======================================
# handlers/exampilot_core.py
# ======================================

import logging
from html import escape

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
)

from helpers import get_or_create_user
from db import get_async_session
# Existing education modules
from handlers.jambpractice import (
    register_handlers as register_jamb_handlers,
    jambpractice_handler,
    open_jamb_subject_mock_screen,
    send_jamb_topic_access_screen,
)
from handlers.waecpractice import (
    register_handlers as register_waec_handlers,
    waecpractice_handler,
    open_waec_subject_mock_screen,
    send_waec_topic_access_screen,
)
from handlers.mockjamb import (
    register_handlers as register_mockjamb_handlers,
    mockjamb_payment_success_handler,
)
from handlers.mockwaec import (
    register_handlers as register_mockwaec_handlers,
    mockwaec_payment_success_handler,
)
from handlers.university import (
    register_handlers as register_university_handlers,
    university_handler,
)

from services.jamb_payments import get_jamb_payment
from services.waec_payment_finalizer import get_waec_payment
from services.university_payments import get_university_payment
from handlers.support import support_conv, admin_reply


logger = logging.getLogger(__name__)


# ============================================================
# EXAMPILOT MAIN MENU
# ============================================================

def build_exampilot_main_keyboard():
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton(
                "JAMB / WAEC / NECO Practice",
                callback_data="exam:hub",
            )
        ],
        [
            InlineKeyboardButton(
                "University Practice",
                callback_data="uni_start",
            )
        ],
        [
            InlineKeyboardButton(
                "Explore Education Options",
                callback_data="menu:education",
            )
        ],
        [
            InlineKeyboardButton(
                "📜 Terms & Conditions",
                callback_data="legal:terms",
            )
        ],
    ])


def build_exampilot_education_keyboard():
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton(
                "JAMB Practice",
                callback_data="jambpractice",
            )
        ],
        [
            InlineKeyboardButton(
                "WAEC / NECO Practice",
                callback_data="waecpractice",
            )
        ],
        [
            InlineKeyboardButton(
                "Mock JAMB (UTME)",
                callback_data="mock:jamb",
            )
        ],
        [
            InlineKeyboardButton(
                "Mock WAEC / NECO",
                callback_data="mock:waec",
            )
        ],
        [
            InlineKeyboardButton(
                "University Practice",
                callback_data="uni_start",
            )
        ],
        [
            InlineKeyboardButton(
                "Tutorials - Coming Soon",
                callback_data="tutorials",
            )
        ],
        [
            InlineKeyboardButton(
                "Back to Home",
                callback_data="menu:main",
            )
        ],
    ])


def build_exampilot_exam_hub_keyboard():
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton(
                "JAMB Practice",
                callback_data="jambpractice",
            )
        ],
        [
            InlineKeyboardButton(
                "WAEC / NECO Practice",
                callback_data="waecpractice",
            )
        ],
        [
            InlineKeyboardButton(
                "Mock JAMB (UTME)",
                callback_data="mock:jamb",
            )
        ],
        [
            InlineKeyboardButton(
                "Mock WAEC / NECO",
                callback_data="mock:waec",
            )
        ],
        [
            InlineKeyboardButton(
                "University Practice",
                callback_data="uni_start",
            )
        ],
        [
            InlineKeyboardButton(
                "Tutorials - Coming Soon",
                callback_data="tutorials",
            )
        ],
        [
            InlineKeyboardButton(
                "Back to Home",
                callback_data="menu:main",
            )
        ],
    ])


# ============================================================
# EXAMPILOT TEXT BUILDERS
# ============================================================

def build_exampilot_start_text(first_name: str) -> str:
    safe_name = escape(first_name or "there")

    return (
        f"Hello, <b>{safe_name}</b>!\n\n"
        "<b>Welcome to ScholarGate!</b>\n"
        "<i>Your Guide to Exam Success.</i>\n\n"
        "Prepare Smart. Pass with Confidence.\n\n"
        "ScholarGate helps you prepare for examinations "
        "through practice questions, mock examinations "
        "and university-level practice.\n\n"
        "<b>Available study areas</b>\n"
        "- JAMB / UTME practice\n"
        "- WAEC / NECO practice\n"
        "- Mock JAMB examinations\n"
        "- Mock WAEC / NECO examinations\n"
        "- University practice\n\n"
        "<i>More learning resources and examination "
        "programmes will be introduced as they become available.</i>\n\n"
        "Choose an option below to begin."
    )


def build_exampilot_education_text() -> str:
    return (
        "<b>SCHOLARGATE - EXAMINATION PREPARATION</b>\n\n"
        "Build confidence, improve your knowledge and prepare "
        "for academic success.\n\n"
        "<b>Available programmes</b>\n"
        "- JAMB / UTME practice and mock examinations\n"
        "- WAEC / NECO practice and mock examinations\n"
        "- University practice\n\n"
        "<b>Coming soon</b>\n"
        "- Standalone tutorials\n"
        "- Additional international examination programmes\n\n"
        "Choose a programme below to continue."
    )


def build_exampilot_exam_hub_text() -> str:
    return (
        "<b>SCHOLARGATE - EXAM PRACTICE HUB</b>\n\n"
        "Prepare with confidence using practice questions "
        "and mock examinations.\n\n"
        "<b>Practice Questions</b>\n"
        "Study subjects and topics at your own pace.\n\n"
        "<b>Mock Examinations</b>\n"
        "Test your readiness with examination simulations.\n\n"
        "<b>University Practice</b>\n"
        "Access university-level subjects and learning modules.\n\n"
        "<b>Tutorials</b>\n"
        "Standalone tutorials are coming soon.\n\n"
        "Select a programme below."
    )


# ============================================================
# PAYMENT RETURN DISPATCHER
# ============================================================

async def _get_verified_payment(
    payment_getter,
    payment_reference: str,
    telegram_user_id: int,
):
    """Load a payment and verify its status and Telegram owner."""
    async with get_async_session() as session:
        payment = await payment_getter(session, payment_reference)

    if not payment:
        return None, "not_found"

    if str(payment.get("payment_status") or "").strip().lower() != "successful":
        return None, "not_confirmed"

    if int(payment.get("user_id") or 0) != int(telegram_user_id):
        return None, "wrong_user"

    return payment, None


async def _handle_payment_return(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    payload: str,
) -> bool:
    """Handle verified ScholarGate payment-return deep links."""
    user = update.effective_user
    message = update.effective_message

    if not user or not message:
        return False

    async def reject_payment(reason: str):
        messages = {
            "not_found": (
                "We could not find this payment record. "
                "Please contact support with your transaction reference."
            ),
            "not_confirmed": (
                "This payment has not yet been confirmed. "
                "Please check again shortly before making another payment."
            ),
            "wrong_user": (
                "This payment belongs to a different Telegram account. "
                "Please open it using the account that made the payment."
            ),
        }
        await message.reply_text(messages.get(reason, messages["not_found"]))

    # Mock examination payments have their own detailed verification,
    # ownership checks and provisioning logic.
    mock_routes = (
        ("payok_mockjamb_", mockjamb_payment_success_handler),
        ("payok_mockwaec_", mockwaec_payment_success_handler),
    )

    for prefix, handler in mock_routes:
        if payload.startswith(prefix):
            payment_reference = payload[len(prefix):]
            if not payment_reference:
                await reject_payment("not_found")
                return True

            await handler(update, context, payment_reference)
            return True

    # JAMB subject-mock payment.
    prefix = "payok_jambmocksubject_"
    if payload.startswith(prefix):
        payment_reference = payload[len(prefix):]
        payment, error = await _get_verified_payment(
            get_jamb_payment, payment_reference, user.id
        )
        if error:
            await reject_payment(error)
            return True

        subject_code = payment.get("subject_code")
        if not subject_code:
            await message.reply_text(
                "Payment is confirmed, but the subject details are unavailable. "
                "Please contact support."
            )
            return True

        await open_jamb_subject_mock_screen(update, context, subject_code)
        return True

    # WAEC subject-mock payment.
    prefix = "payok_waecmocksubject_"
    if payload.startswith(prefix):
        payment_reference = payload[len(prefix):]
        payment, error = await _get_verified_payment(
            get_waec_payment, payment_reference, user.id
        )
        if error:
            await reject_payment(error)
            return True

        subject_code = payment.get("subject_code")
        if not subject_code:
            await message.reply_text(
                "Payment is confirmed, but the subject details are unavailable. "
                "Please contact support."
            )
            return True

        await open_waec_subject_mock_screen(update, context, subject_code)
        return True

    # Regular JAMB topic/practice payment.
    prefix = "payok_jamb_"
    if payload.startswith(prefix):
        payment_reference = payload[len(prefix):]
        payment, error = await _get_verified_payment(
            get_jamb_payment, payment_reference, user.id
        )
        if error:
            await reject_payment(error)
            return True

        subject_code = payment.get("subject_code")
        topic_id = payment.get("topic_id")

        if subject_code and topic_id:
            await send_jamb_topic_access_screen(
                message, context, subject_code, topic_id, user.id
            )
        else:
            await jambpractice_handler(update, context)
        return True

    # Regular WAEC topic/practice payment.
    prefix = "payok_waec_"
    if payload.startswith(prefix):
        payment_reference = payload[len(prefix):]
        payment, error = await _get_verified_payment(
            get_waec_payment, payment_reference, user.id
        )
        if error:
            await reject_payment(error)
            return True

        subject_code = payment.get("subject_code")
        topic_id = payment.get("topic_id")

        if subject_code and topic_id:
            await send_waec_topic_access_screen(
                message, context, subject_code, topic_id, user.id
            )
        else:
            await waecpractice_handler(update, context)
        return True

    # University mock-course and general University payments.
    university_prefixes = (
        "payok_universitymockcourse_",
        "payok_university_",
    )

    for prefix in university_prefixes:
        if payload.startswith(prefix):
            payment_reference = payload[len(prefix):]
            payment, error = await _get_verified_payment(
                get_university_payment, payment_reference, user.id
            )
            if error:
                await reject_payment(error)
                return True

            await message.reply_text(
                "Your University payment has been confirmed."
            )
            await university_handler(update, context)
            return True

    # A payment-failure return does not prove that the provider
    # definitively declined the transaction.
    if payload.startswith("payfail_"):
        await message.reply_text(
            "Your payment has not been confirmed from this return link. "
            "If money was deducted, please check your payment status "
            "or contact support before trying again.",
            reply_markup=build_exampilot_main_keyboard(),
        )
        return True

    return False


# ============================================================
# /START
# ============================================================

async def exampilot_start(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    user = update.effective_user
    message = update.effective_message

    if not user or not message:
        return

    try:
        async with get_async_session() as session:
            await get_or_create_user(
                session,
                tg_id=user.id,
                username=user.username,
            )
            await session.commit()

    except Exception:
        logger.exception(
            "ScholarGate user registration failed | tg_id=%s",
            user.id,
        )
        await message.reply_text(
            "We could not complete your registration right now. "
            "Please try again shortly."
        )
        return

    # Process Flutterwave payment-return deep links.
    start_payload = context.args[0].strip() if context.args else ""

    if start_payload:
        handled = await _handle_payment_return(
            update,
            context,
            start_payload,
        )
        if handled:
            return

    # Preserve the normal ScholarGate welcome experience.
    await message.reply_text(
        build_exampilot_start_text(user.first_name),
        reply_markup=build_exampilot_main_keyboard(),
        parse_mode="HTML",
    )


# ============================================================
# /HELP
# ============================================================

async def exampilot_help(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    message = update.effective_message

    if not message:
        return

    await message.reply_text(
        "<b>ScholarGate Help and Instructions</b>\n\n"
        "Welcome to ScholarGate! Follow these steps to get started:\n\n"
        "<b>1. Start the bot</b>\n"
        "Use /start to open the main menu.\n\n"
        "<b>2. Choose a learning option</b>\n"
        "- JAMB / UTME Practice\n"
        "- WAEC / NECO Practice\n"
        "- Mock JAMB examinations\n"
        "- Mock WAEC / NECO examinations\n"
        "- University Practice\n\n"
        "<b>3. Follow the instructions</b>\n"
        "Select your preferred examination or programme and "
        "follow the on-screen instructions to continue.\n\n"
        "<b>4. Tutorials</b>\n"
        "Standalone tutorials are coming soon.\n\n"
        "<b>5. Need assistance?</b>\n"
        "Use /contact to send a message to our support team.\n\n"
        "Use /start at any time to return to the main menu.",
        parse_mode="HTML",
    )


# ============================================================
# NAVIGATION CALLBACKS
# ============================================================

async def exampilot_main_menu(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    query = update.callback_query

    if not query:
        return

    await query.answer()

    text = build_exampilot_start_text(
        query.from_user.first_name
    )

    await query.edit_message_text(
        text,
        reply_markup=build_exampilot_main_keyboard(),
        parse_mode="HTML",
    )

async def exampilot_terms_menu(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    query = update.callback_query

    if not query:
        return

    await query.answer()

    terms_text = (
        "<b>📘 ScholarGate – Terms &amp; Conditions</b>\n\n"
        "ScholarGate is an independent educational platform "
        "that helps users prepare through practice questions "
        "and learning resources. It is not affiliated with "
        "JAMB, WAEC, NECO, universities or government "
        "examination authorities.\n\n"

        "<b>📚 Educational Services</b>\n"
        "• JAMB, WAEC and NECO practice\n"
        "• Mock examinations and university practice\n"
        "• Tutorials and other learning resources as available\n\n"

        "<b>🎁 Free and Paid Access</b>\n"
        "• Newly registered users currently receive five free "
        "questions on first registration.\n"
        "• Some services require payment.\n"
        "• Paid access is provided after successful payment "
        "confirmation.\n\n"

        "<b>⚖️ Responsible Use</b>\n"
        "Use ScholarGate lawfully and for educational purposes. "
        "Hacking, disrupting or misusing the platform is "
        "not permitted.\n\n"

        "<b>📖 Educational Disclaimer</b>\n"
        "Practice materials support learning and revision. "
        "They do not guarantee examination success or admission.\n\n"

        "<b>🔐 Privacy</b>\n"
        "Your information is handled in accordance with the "
        "ScholarGate Privacy Policy.\n\n"

        "By using ScholarGate, you agree to the applicable "
        "Terms &amp; Conditions and Privacy Policy.\n\n"
        "Please read the full documents below."
    )

    keyboard = InlineKeyboardMarkup([
        [
            InlineKeyboardButton(
                "📜 Read Full Terms & Conditions",
                url="https://naijaprizegate.github.io/scholargate/terms.html",
            )
        ],
        [
            InlineKeyboardButton(
                "🔐 Read Full Privacy Policy",
                url="https://naijaprizegate.github.io/scholargate/privacy.html",
            )
        ],
        [
            InlineKeyboardButton(
                "⬅️ Back to Main Menu",
                callback_data="menu:main",
            )
        ],
    ])

    await query.edit_message_text(
        terms_text,
        reply_markup=keyboard,
        parse_mode="HTML",
    )

async def exampilot_education_menu(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    query = update.callback_query

    if not query:
        return

    await query.answer()

    await query.edit_message_text(
        build_exampilot_education_text(),
        reply_markup=build_exampilot_education_keyboard(),
        parse_mode="HTML",
    )


async def exampilot_exam_hub(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    query = update.callback_query

    if not query:
        return

    await query.answer()

    await query.edit_message_text(
        build_exampilot_exam_hub_text(),
        reply_markup=build_exampilot_exam_hub_keyboard(),
        parse_mode="HTML",
    )


async def exampilot_tutorials_coming_soon(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    query = update.callback_query

    if not query:
        return

    await query.answer()

    await query.message.reply_text(
        "Standalone Tutorials are not available yet.\n\n"
        "We are working towards introducing guided learning "
        "resources on ScholarGate."
    )


# ============================================================
# HANDLER REGISTRATION
# ============================================================

def register_handlers(application: Application):
    # ScholarGate core handlers
    application.add_handler(
        CommandHandler("start", exampilot_start)
    )

    application.add_handler(
        CommandHandler("help", exampilot_help)
    )

    application.add_handler(support_conv)
    application.add_handler(CommandHandler("reply", admin_reply))

    application.add_handler(
        CallbackQueryHandler(
            exampilot_main_menu,
            pattern=r"^menu:main$",
        )
    )

    application.add_handler(
        CallbackQueryHandler(
            exampilot_terms_menu,
            pattern=r"^legal:terms$",
        )
    )

    application.add_handler(
        CallbackQueryHandler(
            exampilot_education_menu,
            pattern=r"^menu:education$",
        )
    )

    application.add_handler(
        CallbackQueryHandler(
            exampilot_exam_hub,
            pattern=r"^exam:hub$",
        )
    )

    application.add_handler(
        CallbackQueryHandler(
            exampilot_tutorials_coming_soon,
            pattern=r"^tutorials$",
        )
    )

    # Existing education modules
    register_jamb_handlers(application)
    register_waec_handlers(application)
    register_mockjamb_handlers(application)
    register_mockwaec_handlers(application)
    register_university_handlers(application)

    logger.info("ScholarGate core and education handlers registered.")
