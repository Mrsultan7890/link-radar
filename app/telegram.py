import asyncio
import logging
import re
import sqlite3
import time
from typing import Any

import httpx

from app.catalog import CATEGORIES, DEFAULT_CHECKS, KINDS, PLATFORMS
from app.config import settings
from app.database import (
    ListingNotFoundError,
    ReportNotFoundError,
    StorageLimitError,
    database,
)
from app.links import LinkValidationError, check_link_reachability, validate_platform_url
from app.submissions import LANGUAGE_PATTERN, build_listing_submission

logger = logging.getLogger(__name__)
TELEGRAM_API = "https://api.telegram.org"
LISTING_ID_PATTERN = re.compile(r"^[0-9a-f-]{36}$")
REPORT_REASONS = {
    "broken": "Broken or expired link",
    "wrong": "Not the community described",
    "spam": "Spam, scam or impersonation",
    "adult": "Adult content is not labeled correctly",
    "other": "Other concern",
}
CHECK_CALLBACK_KEYS = {
    "live": "link_reachable",
    "title": "title_matches",
    "desc": "description_appropriate",
    "category": "category_correct",
    "adult": "adult_label_correct",
    "spam": "spam_and_scam_review",
}
CHECK_LABELS = {
    "platform_link_format": "Platform link format",
    "link_reachable": "Admin confirmed link opens",
    "title_matches": "Title matches destination",
    "description_appropriate": "Description is appropriate",
    "category_correct": "Category and language are right",
    "adult_label_correct": "18+ label is right",
    "spam_and_scam_review": "No obvious spam or scam",
}
SCORE_OPTIONS = (0, 25, 50, 75, 100)
ADMIN_SUBMISSION_TTL_SECONDS = 15 * 60
ADMIN_SUBMISSION_FIELDS = (
    "platform",
    "kind",
    "url",
    "title",
    "description",
    "category",
    "language",
    "is_adult",
)
_admin_submission_drafts: dict[tuple[str, str], dict[str, Any]] = {}
_notification_lock = asyncio.Lock()


def _api_url(method: str) -> str:
    return f"{TELEGRAM_API}/bot{settings.telegram_bot_token}/{method}"


def _telegram_failure_reason(exc: Exception) -> str:
    if not isinstance(exc, httpx.HTTPStatusError):
        return type(exc).__name__

    response = exc.response
    reason = f"HTTP {response.status_code}"
    try:
        payload = response.json()
    except ValueError:
        return reason
    description = payload.get("description") if isinstance(payload, dict) else None
    if isinstance(description, str):
        description = " ".join(description.split())[:160]
        if description:
            reason += f": {description}"
    return reason


def _is_expired_callback_query_error(exc: Exception) -> bool:
    if not isinstance(exc, httpx.HTTPStatusError) or exc.response.status_code != 400:
        return False
    reason = _telegram_failure_reason(exc).lower()
    return "query is too old" in reason or "query id is invalid" in reason


async def _answer_callback_query(
    client: httpx.AsyncClient,
    callback_id: str,
    text: str,
) -> dict[str, Any] | None:
    try:
        return await _telegram_request(
            client,
            "answerCallbackQuery",
            {"callback_query_id": callback_id, "text": text},
        )
    except httpx.HTTPStatusError as exc:
        if not _is_expired_callback_query_error(exc):
            raise
        logger.info("Telegram callback query expired before it could be answered.")
        return None


def _button(text: str, callback: str) -> dict[str, str]:
    return {"text": text, "callback_data": callback}


def _listing_keyboard(item: dict[str, Any]) -> dict[str, Any]:
    listing_id = item["id"]
    checks = item["checks"]
    rows: list[list[dict[str, str]]] = [[
        _button("✓ Platform format passed", f"f:{listing_id}")
    ]]
    rows.append([_button("Check platform link safely", f"l:{listing_id}")])
    for key_group in (("live", "title"), ("desc", "category"), ("adult", "spam")):
        row = []
        for short_key in key_group:
            key = CHECK_CALLBACK_KEYS[short_key]
            checked = bool(checks.get(key))
            short_label = {
                "live": "Link opens",
                "title": "Title fits",
                "desc": "Description okay",
                "category": "Category right",
                "adult": "18+ label right",
                "spam": "No spam/scam",
            }[short_key]
            row.append(
                _button(
                    f"{'✓' if checked else '○'} {short_label}",
                    f"c:{listing_id}:{short_key}:{0 if checked else 1}",
                )
            )
        rows.append(row)
    rows.append([
        _button(
            f"{'✓ ' if item['is_adult'] else ''}Adult / 18+",
            f"d:{listing_id}:{0 if item['is_adult'] else 1}",
        )
    ])
    rows.append([
        _button(
            f"Category: {CATEGORIES[item['category']]}",
            f"m:{listing_id}",
        )
    ])
    rows.append([
        _button(
            f"{'✓ ' if item['is_verified'] else ''}Mark admin-verified",
            f"v:{listing_id}",
        )
    ])
    rows.append([
        _button(
            f"{'● ' if item['score'] == score else ''}{score}",
            f"s:{listing_id}:{score}",
        )
        for score in SCORE_OPTIONS
    ])
    if item["status"] == "pending":
        rows.append([
            _button("Approve", f"a:{listing_id}"),
            _button("Reject", f"r:{listing_id}"),
        ])
    else:
        rows.append([
            _button(
                "Remove listing" if item["status"] == "approved" else "Publish again",
                f"r:{listing_id}" if item["status"] == "approved" else f"a:{listing_id}",
            )
        ])
    return {"inline_keyboard": rows}


def _category_keyboard(listing_id: str) -> dict[str, Any]:
    category_items = list(CATEGORIES.items())
    rows = [
        [
            _button(label, f"cat:{listing_id}:{key}")
            for key, label in category_items[index:index + 3]
        ]
        for index in range(0, len(category_items), 3)
    ]
    rows.append([_button("Back to review", f"back:{listing_id}")])
    return {"inline_keyboard": rows}


def _listing_message(item: dict[str, Any]) -> str:
    checks = item["checks"]
    completed = sum(bool(checks.get(key)) for key in DEFAULT_CHECKS)
    reachability = checks.get("reachability_result")
    reachability_text = (
        f"{reachability.get('result')} (HTTP {reachability.get('status_code')})"
        if isinstance(reachability, dict)
        else "not checked"
    )
    score_text = "not set" if item["score"] is None else f"{item['score']}/100"
    link_health_text = {
        "unknown": "not checked yet",
        "healthy": "responded to the latest automated check",
        "broken": "flagged unavailable after repeated checks",
    }.get(item.get("link_health", "unknown"), "not checked yet")
    status = {
        "pending": "Waiting for review",
        "approved": "Published",
        "rejected": "Not listed",
    }[item["status"]]
    verified = "admin-verified" if item["is_verified"] else "not marked verified"
    score_note = f"Public note: {item['score_note']}\n\n" if item["score_note"] else ""
    return (
        f"{'18+ · ' if item['is_adult'] else ''}Community suggestion · {status}\n\n"
        f"{item['title']}\n"
        f"{PLATFORMS[item['platform']]} · {KINDS[item['kind']]} · "
        f"{CATEGORIES[item['category']]} · {item['language'].upper()}\n\n"
        f"{item['description']}\n\n"
        f"Link: {item['url']}\n"
        f"Automated link status: {link_health_text}\n"
        f"Review steps: {completed}/{len(DEFAULT_CHECKS)} · "
        f"Safe check: {reachability_text}\n"
        f"Admin score: {score_text} · {verified}\n\n"
        f"Set any score: /score {item['id']} 82\n"
        f"Optional public note: /note {item['id']} Short context\n\n"
        f"{score_note}"
        "The safe check never follows redirects or downloads files. "
        "It cannot judge the community's content."
    )


def _report_keyboard(report: dict[str, Any]) -> dict[str, Any]:
    return {
        "inline_keyboard": [[
            _button("Resolve report", f"rr:{report['id']}"),
            _button("Remove listing", f"rm:{report['id']}"),
        ]]
    }


async def _telegram_request(
    client: httpx.AsyncClient,
    method: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    response = await client.post(_api_url(method), json=payload)
    response.raise_for_status()
    result = response.json()
    if not isinstance(result, dict) or result.get("ok") is not True:
        raise RuntimeError("Telegram rejected the request.")
    return result


async def notify_submission(listing: dict[str, Any]) -> bool:
    if not settings.telegram_enabled:
        return False
    if not settings.telegram_admin_id_set:
        logger.warning("Telegram review notification skipped because no admin IDs are configured.")
        return False
    timeout = httpx.Timeout(8.0, connect=4.0)
    async with _notification_lock:
        try:
            latest = await database.get_listing(listing["id"])
            if latest is None or latest["telegram_notified_at"] is not None:
                return True
            async with httpx.AsyncClient(timeout=timeout, trust_env=False) as client:
                await _telegram_request(
                    client,
                    "sendMessage",
                    {
                        "chat_id": settings.telegram_review_chat_id,
                        "text": _listing_message(latest),
                        "disable_web_page_preview": True,
                        "reply_markup": _listing_keyboard(latest),
                    },
                )
            await database.mark_listing_notified(latest["id"])
            return True
        except (httpx.HTTPError, ValueError, RuntimeError) as exc:
            logger.error("Unable to send Telegram review notification (%s)", type(exc).__name__)
            return False


async def notify_report(report: dict[str, Any], listing: dict[str, Any]) -> bool:
    if not settings.telegram_enabled or not settings.telegram_admin_id_set:
        return False
    text = (
        f"Listing report · {REPORT_REASONS.get(report['reason'], 'Other concern')}\n"
        f"{listing['title']} · {PLATFORMS[listing['platform']]}\n"
        f"{listing['url']}\n"
        f"Details: {report['details'] or 'No extra details.'}"
    )
    try:
        timeout = httpx.Timeout(8.0, connect=4.0)
        async with _notification_lock:
            latest_report = await database.get_report(report["id"])
            if latest_report is None or latest_report["telegram_notified_at"] is not None:
                return True
            async with httpx.AsyncClient(timeout=timeout, trust_env=False) as client:
                await _telegram_request(
                    client,
                    "sendMessage",
                    {
                        "chat_id": settings.telegram_review_chat_id,
                        "text": text,
                        "disable_web_page_preview": True,
                        "reply_markup": _report_keyboard(latest_report),
                    },
                )
            await database.mark_report_notified(latest_report["id"])
        return True
    except (httpx.HTTPError, ValueError, RuntimeError) as exc:
        logger.error("Unable to send Telegram report notification (%s)", type(exc).__name__)
        return False


async def notify_link_health(listing: dict[str, Any]) -> bool:
    if not settings.telegram_review_enabled:
        return False
    timeout = httpx.Timeout(8.0, connect=4.0)
    async with _notification_lock:
        try:
            latest = await database.get_listing(listing["id"])
            if (
                latest is None
                or latest["status"] != "approved"
                or latest["link_health"] != "broken"
                or latest["link_health_notified_at"] is not None
            ):
                return True
            text = (
                "⚠️ Automated checks received HTTP 404/410 twice in a row. "
                "Review this listing before removing it.\n\n"
                f"{_listing_message(latest)}"
            )
            async with httpx.AsyncClient(timeout=timeout, trust_env=False) as client:
                await _telegram_request(
                    client,
                    "sendMessage",
                    {
                        "chat_id": settings.telegram_review_chat_id,
                        "text": text,
                        "disable_web_page_preview": True,
                        "reply_markup": _listing_keyboard(latest),
                    },
                )
            await database.mark_link_health_notified(latest["id"])
            return True
        except (httpx.HTTPError, ValueError, RuntimeError) as exc:
            logger.error(
                "Unable to send Telegram link-health notification (%s)",
                type(exc).__name__,
            )
            return False


async def dispatch_pending_notifications() -> None:
    if not settings.telegram_review_enabled:
        return
    listings = await database.pending_listing_notifications()
    for listing in listings:
        await notify_submission(listing)
    reports = await database.pending_report_notifications()
    for report in reports:
        listing = await database.get_listing(report["listing_id"])
        if listing is not None:
            await notify_report(report, listing)
    link_health_alerts = await database.pending_link_health_notifications()
    for listing in link_health_alerts:
        await notify_link_health(listing)


async def notification_worker() -> None:
    if not settings.telegram_review_enabled:
        return
    while True:
        try:
            await dispatch_pending_notifications()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error("Telegram outbox delivery failed (%s)", type(exc).__name__)
        await asyncio.sleep(30)


def _message_location(callback: dict[str, Any]) -> tuple[str, int] | None:
    message = callback.get("message")
    if not isinstance(message, dict):
        return None
    chat = message.get("chat")
    message_id = message.get("message_id")
    if not isinstance(chat, dict) or message_id is None:
        return None
    if str(chat.get("id")) != settings.telegram_review_chat_id:
        return None
    return str(chat["id"]), int(message_id)


async def _refresh_listing_message(
    client: httpx.AsyncClient,
    callback: dict[str, Any],
    listing: dict[str, Any],
) -> None:
    location = _message_location(callback)
    if location is None:
        return
    chat_id, message_id = location
    await _telegram_request(
        client,
        "editMessageText",
        {
            "chat_id": chat_id,
            "message_id": message_id,
            "text": _listing_message(listing),
            "disable_web_page_preview": True,
            "reply_markup": _listing_keyboard(listing),
        },
    )


async def _handle_listing_callback(
    client: httpx.AsyncClient,
    callback: dict[str, Any],
    action_data: list[str],
) -> None:
    action = action_data[0]
    listing_id = action_data[1] if len(action_data) > 1 else ""
    if not LISTING_ID_PATTERN.fullmatch(listing_id):
        raise ValueError("Invalid listing ID.")
    listing = await database.get_listing(listing_id)
    if listing is None:
        raise ListingNotFoundError(listing_id)
    if action == "l":
        await _answer_callback_query(
            client,
            callback["id"],
            "Checking the allowlisted platform link safely…",
        )
        try:
            link = validate_platform_url(listing["platform"], listing["url"])
            result = await check_link_reachability(link)
            listing = await database.set_reachability(listing_id, result)
        except LinkValidationError:
            result = {
                "reachable": False,
                "status_code": 0,
                "result": "format_rejected",
            }
            listing = await database.set_reachability(listing_id, result)
        await _refresh_listing_message(client, callback, listing)
        return
    if action == "f":
        await _answer_callback_query(
            client,
            callback["id"],
            "The supported platform URL format passed automatically.",
        )
        return
    if action == "m":
        location = _message_location(callback)
        if location is None:
            return
        await _answer_callback_query(
            client,
            callback["id"],
            "Choose the best-fit category.",
        )
        await _telegram_request(
            client,
            "editMessageReplyMarkup",
            {
                "chat_id": location[0],
                "message_id": location[1],
                "reply_markup": _category_keyboard(listing_id),
            },
        )
        return
    if action == "back":
        await _answer_callback_query(
            client,
            callback["id"],
            "Review checklist.",
        )
        await _refresh_listing_message(client, callback, listing)
        return
    if action == "cat":
        if len(action_data) != 3 or action_data[2] not in CATEGORIES:
            raise ValueError("Choose a listed category.")
        category = action_data[2]
        listing = await database.update_telegram_progress(
            listing_id,
            action="category_updated",
            category=category,
        )
    elif action == "c":
        if len(action_data) != 4:
            raise ValueError("Invalid checklist action.")
        short_key, value = action_data[2], action_data[3]
        if short_key == "format" or short_key not in CHECK_CALLBACK_KEYS or value not in {"0", "1"}:
            raise ValueError("Invalid checklist action.")
        listing = await database.update_telegram_progress(
            listing_id,
            action=f"review_check_{CHECK_CALLBACK_KEYS[short_key]}",
            check_key=CHECK_CALLBACK_KEYS[short_key],
            check_value=value == "1",
        )
    elif action == "s":
        if len(action_data) != 3:
            raise ValueError("Invalid score action.")
        score = int(action_data[2])
        if score not in SCORE_OPTIONS:
            raise ValueError("Choose a score shown in the bot.")
        listing = await database.update_telegram_progress(
            listing_id,
            action="review_score_set",
            score=score,
            set_score=True,
        )
    elif action == "d":
        if len(action_data) != 3 or action_data[2] not in {"0", "1"}:
            raise ValueError("Invalid adult-label action.")
        is_adult = action_data[2] == "1"
        listing = await database.update_telegram_progress(
            listing_id,
            action="adult_label_updated",
            is_adult=is_adult,
        )
    elif action == "v":
        if not listing["is_verified"] and listing["status"] == "pending":
            await _answer_callback_query(
                client,
                callback["id"],
                "Approve the listing first, then mark it admin-verified.",
            )
            return
        if not listing["is_verified"] and not all(listing["checks"].values()):
            await _answer_callback_query(
                client,
                callback["id"],
                "Complete every review check before verifying.",
            )
            return
        listing = await database.update_telegram_progress(
            listing_id,
            action="admin_verification_toggled",
            is_verified=not listing["is_verified"],
        )
    elif action in {"a", "r"}:
        listing = await database.telegram_decide(
            listing_id,
            "approve" if action == "a" else "reject",
        )
    else:
        raise ValueError("Unknown review action.")
    await _answer_callback_query(
        client,
        callback["id"],
        f"Saved: {listing['status']} · score {listing['score'] if listing['score'] is not None else 'not set'}.",
    )
    await _refresh_listing_message(client, callback, listing)


async def _handle_report_callback(
    client: httpx.AsyncClient,
    callback: dict[str, Any],
    action: str,
    report_id: str,
) -> None:
    if not LISTING_ID_PATTERN.fullmatch(report_id):
        raise ValueError("Invalid report ID.")
    report = await database.get_report(report_id)
    if report is None:
        raise ReportNotFoundError(report_id)
    await database.resolve_report(
        report_id,
        remove_listing=action == "rm",
    )
    await _answer_callback_query(
        client,
        callback["id"],
        "Listing removed." if action == "rm" else "Report marked resolved.",
    )
    location = _message_location(callback)
    if location is not None:
        await _telegram_request(
            client,
            "editMessageReplyMarkup",
            {
                "chat_id": location[0],
                "message_id": location[1],
                "reply_markup": {"inline_keyboard": []},
            },
        )


async def _handle_update(client: httpx.AsyncClient, update: dict[str, Any]) -> None:
    callback = update.get("callback_query")
    if not isinstance(callback, dict):
        message = update.get("message")
        if isinstance(message, dict):
            await _handle_admin_message(client, message)
        return
    callback_id = callback.get("id")
    sender = callback.get("from")
    sender_id = str(sender.get("id", "")) if isinstance(sender, dict) else ""
    location = _message_location(callback)
    if sender_id not in settings.telegram_admin_id_set or location is None:
        if isinstance(callback_id, str):
            await _answer_callback_query(
                client,
                callback_id,
                "Not authorized.",
            )
        return
    data = callback.get("data")
    if not isinstance(data, str) or len(data) > 64:
        return
    action_data = data.split(":")
    try:
        if action_data[0] in {"rr", "rm"} and len(action_data) == 2:
            await _handle_report_callback(
                client,
                callback,
                action_data[0],
                action_data[1],
            )
        else:
            await _handle_listing_callback(client, callback, action_data)
    except (ValueError, ListingNotFoundError, ReportNotFoundError):
        await _answer_callback_query(
            client,
            callback_id,
            "That review action is no longer available.",
        )
    except Exception as exc:
        logger.error(
            "Telegram moderation action failed (%s)",
            _telegram_failure_reason(exc),
        )
        await _answer_callback_query(
            client,
            callback_id,
            "Could not save the review.",
        )


async def _handle_admin_message(
    client: httpx.AsyncClient,
    message: dict[str, Any],
) -> None:
    sender = message.get("from")
    chat = message.get("chat")
    sender_id = str(sender.get("id", "")) if isinstance(sender, dict) else ""
    if (
        sender_id not in settings.telegram_admin_id_set
        or not isinstance(chat, dict)
        or str(chat.get("id")) != settings.telegram_review_chat_id
    ):
        return
    text = message.get("text")
    if not isinstance(text, str):
        return
    draft_key = (str(chat["id"]), sender_id)
    draft = _admin_submission_drafts.get(draft_key)
    if draft and time.monotonic() - draft["updated_at"] > ADMIN_SUBMISSION_TTL_SECONDS:
        _admin_submission_drafts.pop(draft_key, None)
        if not text.strip().startswith("/submit"):
            await _send_admin_reply(
                client,
                message,
                "That /submit session expired. Start again with /submit.",
            )
            return
    if len(text) > 2_048:
        if draft_key in _admin_submission_drafts:
            await _send_admin_reply(
                client,
                message,
                "That reply is too long. Please try a shorter value.",
            )
        return
    parts = text.strip().split(maxsplit=2)
    command = parts[0].split("@", 1)[0].lower() if parts else ""
    if command == "/submit":
        if len(parts) != 1:
            await _send_admin_reply(
                client,
                message,
                "Use /submit without arguments to start a new listing.",
            )
            return
        _admin_submission_drafts[draft_key] = {
            "values": {},
            "step": ADMIN_SUBMISSION_FIELDS[0],
            "updated_at": time.monotonic(),
        }
        await _send_admin_reply(
            client,
            message,
            "Admin submission started. Reply to each prompt; the listing stays "
            f"pending review.\n\n{_admin_submission_prompt('platform')}",
        )
        return
    if command == "/cancel":
        if len(parts) != 1:
            await _send_admin_reply(
                client,
                message,
                "Use /cancel without arguments.",
            )
            return
        was_active = _admin_submission_drafts.pop(draft_key, None) is not None
        reply = "Submission cancelled." if was_active else "There is no active submission to cancel."
        await _send_admin_reply(client, message, reply)
        return
    if not text.lstrip().startswith("/"):
        if draft_key in _admin_submission_drafts:
            reply = await _advance_admin_submission(draft_key, text.strip())
            await _send_admin_reply(client, message, reply)
        return
    if len(text) > 512:
        await _send_admin_reply(client, message, "Commands must be 512 characters or fewer.")
        return
    reply = (
        "Use /score <listing-id> <0-100>, /note <listing-id> <short note>, "
        "/submit, /cancel, or /storage."
    )
    try:
        if command == "/help":
            reply = (
                "Review controls are on each suggestion. "
                "Set an exact score with /score <listing-id> <0-100>. "
                "Add a short public note with /note <listing-id> <text>. "
                "Add a pending listing with /submit and cancel a draft with /cancel. "
                "Check the local database quota with /storage."
            )
        elif command == "/storage" and len(parts) == 1:
            metrics = database.storage_metrics()
            reply = (
                f"Local database: {metrics['size_bytes']:,} / "
                f"{metrics['max_bytes']:,} bytes "
                f"({metrics['used_percent']}%)."
            )
            if metrics["soft_limit_reached"]:
                reply += " Warning: the configured storage alert threshold has been reached."
        elif command == "/score" and len(parts) == 3:
            listing_id, raw_score = parts[1], parts[2]
            if not LISTING_ID_PATTERN.fullmatch(listing_id):
                raise ValueError
            score = int(raw_score)
            if not 0 <= score <= 100:
                raise ValueError
            listing = await database.update_telegram_progress(
                listing_id,
                action="review_score_set",
                score=score,
                set_score=True,
            )
            reply = f"Saved score {score}/100 for “{listing['title']}”."
        elif command == "/note" and len(parts) == 3:
            listing_id, note = parts[1], parts[2].strip()
            if (
                not LISTING_ID_PATTERN.fullmatch(listing_id)
                or not note
                or len(note) > 180
            ):
                raise ValueError
            listing = await database.update_telegram_progress(
                listing_id,
                action="review_score_note_set",
                score_note=note,
                set_score_note=True,
            )
            reply = f"Saved the public note for “{listing['title']}”."
    except ListingNotFoundError:
        reply = "That listing could not be found."
    except (ValueError, TypeError):
        reply = "Check the listing ID and score. Scores must be from 0 to 100."
    await _send_admin_reply(client, message, reply)


async def _advance_admin_submission(
    draft_key: tuple[str, str],
    answer: str,
) -> str:
    draft = _admin_submission_drafts[draft_key]
    values = draft["values"]
    field = draft["step"]
    value = answer.strip()
    error: str | None = None
    adult_category_changed = False

    if field == "platform":
        value = _catalog_choice(value, PLATFORMS)
        if value is None:
            error = "Choose Telegram, WhatsApp, Discord, or Signal."
        else:
            values[field] = value
    elif field == "kind":
        value = _catalog_choice(value, KINDS)
        if value is None:
            error = f"Choose a listing type: {', '.join(KINDS.values())}."
        else:
            values[field] = value
    elif field == "url":
        try:
            link = validate_platform_url(values["platform"], value)
            values[field] = link.url
        except LinkValidationError as exc:
            error = str(exc)
    elif field == "title":
        if not 2 <= len(value) <= 72:
            error = "The title must be 2–72 characters."
        else:
            values[field] = value
    elif field == "description":
        if value.casefold() == "skip":
            values[field] = ""
        elif len(value) > 280:
            error = "The description must be 280 characters or fewer."
        else:
            values[field] = value
    elif field == "category":
        value = _catalog_choice(value, CATEGORIES)
        if value is None:
            error = f"Choose a category: {', '.join(CATEGORIES.values())}."
        else:
            values[field] = value
    elif field == "language":
        if not 2 <= len(value) <= 16 or not LANGUAGE_PATTERN.fullmatch(value):
            error = "Enter a language code like en or hi."
        else:
            values[field] = value.lower()
    else:
        answer_lower = value.casefold()
        if answer_lower in {"yes", "y"}:
            values["is_adult"] = True
        elif answer_lower in {"no", "n"}:
            values["is_adult"] = False
            if values.get("category") == "adult":
                values["category"] = "other"
                adult_category_changed = True
        else:
            error = "Reply yes or no."

    draft["updated_at"] = time.monotonic()
    if error:
        return f"{error}\n\n{_admin_submission_prompt(field)}"

    field_index = ADMIN_SUBMISSION_FIELDS.index(field)
    if field_index + 1 < len(ADMIN_SUBMISSION_FIELDS):
        next_field = ADMIN_SUBMISSION_FIELDS[field_index + 1]
        draft["step"] = next_field
        return _admin_submission_prompt(next_field)

    try:
        item = build_listing_submission(values)
        await database.create_listing(item)
    except ValueError as exc:
        _admin_submission_drafts.pop(draft_key, None)
        return f"Could not submit this listing: {exc}"
    except StorageLimitError:
        _admin_submission_drafts.pop(draft_key, None)
        return (
            "Could not save the listing: the local database is at its "
            "configured storage limit."
        )
    except sqlite3.IntegrityError as exc:
        _admin_submission_drafts.pop(draft_key, None)
        if "listings.url" in str(exc):
            return "That link has already been submitted."
        logger.error("Telegram admin listing insert failed (%s)", type(exc).__name__)
        return "Could not save the listing because of a database constraint."
    except sqlite3.Error as exc:
        _admin_submission_drafts.pop(draft_key, None)
        logger.error("Telegram admin listing insert failed (%s)", type(exc).__name__)
        return "Could not save the listing because of a database error."

    _admin_submission_drafts.pop(draft_key, None)
    reply = (
        f"Saved “{item['title']}” as pending review. "
        "It stays private until approved."
    )
    if adult_category_changed:
        reply += " Category changed from Adult (18+) to Other because you answered no."
    return reply


def _catalog_choice(value: str, catalog: dict[str, str]) -> str | None:
    normalized = value.casefold()
    return next(
        (
            key
            for key, label in catalog.items()
            if normalized in {key.casefold(), label.casefold()}
        ),
        None,
    )


def _admin_submission_prompt(field: str) -> str:
    prompts = {
        "platform": "Choose a platform: Telegram, WhatsApp, Discord, or Signal.",
        "kind": f"Choose a listing type: {', '.join(KINDS.values())}.",
        "url": "Send the public invite or community URL.",
        "title": "Send a title (2–72 characters).",
        "description": (
            "Send an optional description (up to 280 characters), or reply "
            "skip to leave it blank."
        ),
        "category": f"Choose a category: {', '.join(CATEGORIES.values())}.",
        "language": "Send a language code like en or hi.",
        "is_adult": (
            "Is this community intended for adults (18+)? Reply yes or no. "
            "If you chose Adult and reply no, the category changes to Other."
        ),
    }
    return prompts[field]


async def _send_admin_reply(
    client: httpx.AsyncClient,
    message: dict[str, Any],
    text: str,
) -> None:
    await _telegram_request(
        client,
        "sendMessage",
        {
            "chat_id": settings.telegram_review_chat_id,
            "reply_to_message_id": message.get("message_id"),
            "text": text,
            "disable_web_page_preview": True,
        },
    )


async def run_review_bot() -> None:
    if not settings.telegram_review_enabled:
        return
    timeout = httpx.Timeout(35.0, connect=5.0)
    offset: int | None = None
    async with httpx.AsyncClient(timeout=timeout, trust_env=False) as client:
        while True:
            try:
                params: dict[str, Any] = {
                    "timeout": 25,
                    "allowed_updates": ["message", "callback_query"],
                }
                if offset is not None:
                    params["offset"] = offset
                response = await client.get(_api_url("getUpdates"), params=params)
                response.raise_for_status()
                result = response.json()
                updates = result.get("result", []) if isinstance(result, dict) else None
                if not isinstance(updates, list):
                    raise RuntimeError("Telegram returned an invalid updates response.")
                for update in updates:
                    if not isinstance(update, dict):
                        continue
                    update_id = update.get("update_id")
                    await _handle_update(client, update)
                    if isinstance(update_id, int):
                        offset = update_id + 1
            except asyncio.CancelledError:
                raise
            except (httpx.HTTPError, ValueError, RuntimeError) as exc:
                logger.error(
                    "Telegram review bot polling failed (%s)",
                    _telegram_failure_reason(exc),
                )
                await asyncio.sleep(5)
