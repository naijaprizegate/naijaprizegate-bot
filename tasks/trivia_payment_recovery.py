# ======================================================
# tasks/trivia_payment_recovery.py
# ======================================================
"""
Background worker for automatic Flutterwave Trivia payment recovery.

Discovery: every 5 minutes.
Job polling: every 60 seconds.
Each claimed job receives a fresh database session.
"""

import asyncio

from db import get_async_session
from logger import logger

from services.payment_recovery import (
    enqueue_eligible_payment_recoveries,
    claim_payment_recovery_jobs,
)

from services.trivia_payment_recovery_worker import (
    process_trivia_recovery_job,
)


POLL_INTERVAL_SECONDS = 60
DISCOVERY_INTERVAL_SECONDS = 300
BATCH_SIZE = 1
LEASE_SECONDS = 300


async def trivia_payment_recovery_loop():
    """Discover, claim and process eligible payment recovery jobs."""

    loop = asyncio.get_running_loop()
    last_discovery = 0.0

    logger.info("Trivia payment recovery background task started.")

    while True:
        try:
            # Discover eligible payment records every five minutes.
            if loop.time() - last_discovery >= DISCOVERY_INTERVAL_SECONDS:
                async with get_async_session() as session:
                    discovered = await enqueue_eligible_payment_recoveries(
                        session
                    )

                logger.info(
                    "Payment recovery discovery completed: %s",
                    str(discovered),
                )

                last_discovery = loop.time()

            # Claim due jobs.
            async with get_async_session() as session:
                claimed_jobs = await claim_payment_recovery_jobs(
                    session,
                    batch_size=BATCH_SIZE,
                    lease_seconds=LEASE_SECONDS,
                )

            if claimed_jobs:
                logger.info(
                    "Payment recovery worker claimed %s job(s).",
                    len(claimed_jobs),
                )

            # Process each job using its own fresh session.
            for claimed_job in claimed_jobs:
                try:
                    async with get_async_session() as session:
                        result = await process_trivia_recovery_job(
                            session,
                            claimed_job,
                        )

                    logger.info(
                        "Payment recovery job %s finished with result: %s",
                        claimed_job.get("id"),
                        result,
                    )

                except Exception:
                    logger.exception(
                        "Error processing payment recovery job %s",
                        claimed_job.get("id"),
                    )

        except asyncio.CancelledError:
            logger.info("Trivia payment recovery task is stopping.")
            raise

        except Exception:
            logger.exception("Trivia payment recovery loop error.")

        await asyncio.sleep(POLL_INTERVAL_SECONDS)
