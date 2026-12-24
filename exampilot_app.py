import hmac
import os
import re
import traceback

from dotenv import load_dotenv

# Load local environment variables before importing database-dependent modules.
load_dotenv()

from fastapi import FastAPI, HTTPException, Request
from telegram import Update, BotCommand
from telegram.ext import Application
from telegram.request import HTTPXRequest

from logging_setup import logger, tg_error_handler
from handlers.exampilot_core import register_handlers


EXAMPILOT_BOT_TOKEN = os.getenv("EXAMPILOT_BOT_TOKEN", "").strip()
EXAMPILOT_BOT_USERNAME = os.getenv("EXAMPILOT_BOT_USERNAME", "").strip().lstrip("@")
EXAMPILOT_WEBHOOK_SECRET = os.getenv("EXAMPILOT_WEBHOOK_SECRET", "").strip()
EXAMPILOT_BASE_URL = os.getenv("EXAMPILOT_BASE_URL", "").strip().rstrip("/")

app = FastAPI(title="ScholarGate API")

application = None
BOT_READY = False
_application_initialized = False
_application_started = False


def _configuration_ready() -> bool:
    return all((
        EXAMPILOT_BOT_TOKEN,
        EXAMPILOT_WEBHOOK_SECRET,
        EXAMPILOT_BASE_URL,
    ))


@app.get("/")
async def root():
    return {
        "service": "ScholarGate",
        "status": "running",
        "telegram_configured": _configuration_ready(),
        "telegram_ready": BOT_READY,
    }


@app.get("/health")
async def health():
    return {
        "service": "ScholarGate",
        "status": "healthy",
        "telegram_configured": _configuration_ready(),
        "telegram_ready": BOT_READY,
    }


@app.on_event("startup")
async def startup():
    global application, BOT_READY
    global _application_initialized, _application_started

    if not _configuration_ready():
        logger.warning(
            "ScholarGate Telegram bot is not configured. "
            "The API will remain available without starting the bot."
        )
        return

    try:
        request = HTTPXRequest(
            connection_pool_size=20,
            connect_timeout=30,
            read_timeout=30,
            write_timeout=30,
            pool_timeout=30,
        )

        application = (
            Application.builder()
            .token(EXAMPILOT_BOT_TOKEN)
            .request(request)
            .build()
        )

        register_handlers(application)
        application.add_error_handler(tg_error_handler)

        await application.initialize()
        _application_initialized = True

        await application.bot.set_my_commands([
            BotCommand("start", "Start ScholarGate"),
            BotCommand("help", "Help and instructions"),
            BotCommand("contact", "Contact support"),
        ])

        application.bot_data["username"] = EXAMPILOT_BOT_USERNAME
        application.bot_data["product_name"] = "ScholarGate"

        webhook_url = f"{EXAMPILOT_BASE_URL}/telegram/webhook"

        await application.bot.set_webhook(
            url=webhook_url,
            secret_token=EXAMPILOT_WEBHOOK_SECRET,
        )
        await application.start()

        _application_started = True
        BOT_READY = True

        logger.info("ScholarGate Telegram application started successfully.")

    except Exception:
        logger.exception("ScholarGate startup failed.")

        if application is not None:
            try:
                if _application_started:
                    await application.stop()
                    _application_started = False

                if _application_initialized:
                    await application.shutdown()
                    _application_initialized = False
            except Exception:
                logger.exception("ScholarGate startup cleanup failed.")

        application = None
        BOT_READY = False
        raise


@app.post("/telegram/webhook")
async def telegram_webhook(request: Request):
    supplied_secret = request.headers.get(
        "X-Telegram-Bot-Api-Secret-Token", ""
    )

    if (
        not EXAMPILOT_WEBHOOK_SECRET
        or not hmac.compare_digest(
            supplied_secret, EXAMPILOT_WEBHOOK_SECRET
        )
    ):
        raise HTTPException(status_code=403, detail="Invalid webhook secret")

    if application is None or not BOT_READY:
        raise HTTPException(
            status_code=503,
            detail="ScholarGate bot is not ready",
        )

    try:
        payload = await request.json()
        update = Update.de_json(payload, application.bot)
        await application.process_update(update)

    except Exception:
        clean_trace = re.sub(
            r"\b\d{9,10}:[A-Za-z0-9_-]{35,}\b",
            "[SECRET]",
            traceback.format_exc(),
        )
        logger.error(
            "Error while processing ScholarGate webhook update:\n%s",
            clean_trace,
        )
        raise HTTPException(status_code=500, detail="Update processing failed")

    return {"ok": True}


@app.on_event("shutdown")
async def shutdown():
    global application, BOT_READY
    global _application_initialized, _application_started

    BOT_READY = False

    if application is None:
        return

    try:
        if _application_started:
            await application.stop()
            _application_started = False

        if _application_initialized:
            await application.shutdown()
            _application_initialized = False

        logger.info("ScholarGate Telegram application stopped.")

    except Exception:
        logger.exception("ScholarGate shutdown encountered an error.")

    finally:
        application = None
