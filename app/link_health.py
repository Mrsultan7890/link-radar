import asyncio
from datetime import datetime, timedelta, timezone
import logging

from app.database import Database, database, now_iso
from app.links import LinkValidationError, check_link_reachability, validate_platform_url

LINK_CHECK_INTERVAL = timedelta(hours=24)
LINK_CHECK_BATCH_SIZE = 5
LINK_CHECK_POLL_SECONDS = 60 * 60
BROKEN_LINK_RETENTION = timedelta(days=30)
logger = logging.getLogger(__name__)


async def link_health_worker(database_instance: Database = database) -> None:
    while True:
        try:
            checked_before = (
                datetime.now(timezone.utc) - LINK_CHECK_INTERVAL
            ).isoformat(timespec="seconds")
            candidates = await database_instance.link_check_candidates(
                checked_before=checked_before,
                limit=LINK_CHECK_BATCH_SIZE,
            )
            for listing in candidates:
                try:
                    try:
                        link = validate_platform_url(
                            listing["platform"],
                            listing["url"],
                        )
                        result = await check_link_reachability(link)
                    except LinkValidationError:
                        result = {
                            "reachable": False,
                            "status_code": 0,
                            "result": "format_rejected",
                        }
                    await database_instance.record_link_health_check(
                        listing["id"],
                        result,
                        checked_at=now_iso(),
                    )
                except Exception as exc:
                    logger.error(
                        "Automated link-health check failed for a listing (%s)",
                        type(exc).__name__,
                    )
            removed = await database_instance.delete_stale_broken_listings(
                broken_before=(
                    datetime.now(timezone.utc) - BROKEN_LINK_RETENTION
                ).isoformat(timespec="seconds"),
                confirmed_after=checked_before,
            )
            if removed:
                logger.info("Permanently removed %d long-broken listings", removed)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error("Automated link-health check failed (%s)", type(exc).__name__)
        await asyncio.sleep(LINK_CHECK_POLL_SECONDS)
