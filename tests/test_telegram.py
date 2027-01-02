import asyncio

import httpx
import pytest

from app import telegram
from app.database import Database


def _new_listing():
    return {
        "id": "12345678-1234-1234-1234-123456789abc",
        "platform": "telegram",
        "kind": "group",
        "category": "technology",
        "language": "en",
        "url": "https://t.me/community_name",
        "host": "t.me",
        "title": "A useful community",
        "description": "A place to discuss useful technology.",
        "is_adult": False,
    }


def test_httpx_request_logs_are_suppressed():
    import logging

    from app import main

    assert logging.getLogger("httpx").getEffectiveLevel() >= logging.WARNING


def test_telegram_http_error_summary_includes_status_without_request_url():
    request = httpx.Request(
        "POST",
        "https://api.telegram.org/botsecret-token/sendMessage",
    )
    response = httpx.Response(
        401,
        json={"ok": False, "description": "Unauthorized"},
        request=request,
    )
    error = httpx.HTTPStatusError(
        "Request failed",
        request=request,
        response=response,
    )

    reason = telegram._telegram_failure_reason(error)

    assert reason == "HTTP 401: Unauthorized"
    assert "secret-token" not in reason


def test_expired_callback_query_does_not_raise_or_retry(monkeypatch, caplog):
    caplog.set_level("INFO", logger="app.telegram")
    request = httpx.Request("POST", "https://api.telegram.org/botsecret-token/answer")
    response = httpx.Response(
        400,
        json={
            "ok": False,
            "description": "Bad Request: query is too old and response timeout expired",
        },
        request=request,
    )
    error = httpx.HTTPStatusError(
        "Request failed",
        request=request,
        response=response,
    )

    async def fail_with_expired_query(*args, **kwargs):
        raise error

    monkeypatch.setattr(telegram, "_telegram_request", fail_with_expired_query)

    asyncio.run(telegram._answer_callback_query(None, "expired-id", "Saved"))

    assert "callback query expired" in caplog.text
    assert "secret-token" not in caplog.text


def test_telegram_score_controls_require_authorized_admin(tmp_path, monkeypatch):
    database = Database(str(tmp_path / "directory.db"))
    monkeypatch.setattr(telegram, "database", database)
    monkeypatch.setattr(telegram.settings, "telegram_admin_ids", "123")
    monkeypatch.setattr(telegram.settings, "telegram_review_chat_id", "-10042")
    asyncio.run(database.initialize())
    asyncio.run(database.create_listing(_new_listing()))
    requests = []

    async def fake_telegram_request(client, method, payload):
        requests.append((method, payload))
        return {"ok": True}

    monkeypatch.setattr(telegram, "_telegram_request", fake_telegram_request)

    authorized = {
        "callback_query": {
            "id": "callback-1",
            "from": {"id": 123},
            "message": {
                "chat": {"id": -10042},
                "message_id": 7,
            },
            "data": "s:12345678-1234-1234-1234-123456789abc:75",
        }
    }
    asyncio.run(telegram._handle_update(None, authorized))
    assert asyncio.run(database.get_listing(_new_listing()["id"]))["score"] == 75

    unauthorized = {
        "callback_query": {
            "id": "callback-2",
            "from": {"id": 456},
            "message": {
                "chat": {"id": -10042},
                "message_id": 7,
            },
            "data": "s:12345678-1234-1234-1234-123456789abc:100",
        }
    }
    asyncio.run(telegram._handle_update(None, unauthorized))
    assert asyncio.run(database.get_listing(_new_listing()["id"]))["score"] == 75
    assert requests[-1][1]["text"] == "Not authorized."


def test_telegram_admin_can_set_exact_score_and_inspect_storage(tmp_path, monkeypatch):
    database = Database(str(tmp_path / "directory.db"))
    monkeypatch.setattr(telegram, "database", database)
    monkeypatch.setattr(telegram.settings, "telegram_admin_ids", "123")
    monkeypatch.setattr(telegram.settings, "telegram_review_chat_id", "-10042")
    asyncio.run(database.initialize())
    asyncio.run(database.create_listing(_new_listing()))
    replies = []

    async def fake_telegram_request(client, method, payload):
        replies.append(payload["text"])
        return {"ok": True}

    monkeypatch.setattr(telegram, "_telegram_request", fake_telegram_request)

    async def send_message(text):
        await telegram._handle_admin_message(
            None,
            {
                "from": {"id": 123},
                "chat": {"id": -10042},
                "message_id": 8,
                "text": text,
            },
        )

    asyncio.run(
        send_message("/score 12345678-1234-1234-1234-123456789abc 82")
    )
    assert asyncio.run(database.get_listing(_new_listing()["id"]))["score"] == 82
    asyncio.run(send_message("/storage"))
    assert "Local database:" in replies[-1]


def test_polling_does_not_acknowledge_update_before_handling_succeeds(monkeypatch):
    monkeypatch.setattr(telegram.settings, "telegram_bot_token", "test-token")
    monkeypatch.setattr(telegram.settings, "telegram_admin_ids", "123")
    monkeypatch.setattr(telegram.settings, "telegram_review_chat_id", "-10042")
    requests = []

    class FakeResponse:
        def raise_for_status(self):
            return None

        def json(self):
            return {
                "ok": True,
                "result": [
                    {
                        "update_id": 17,
                        "message": {"from": {"id": 123}, "text": "/help"},
                    }
                ],
            }

    class FakeClient:
        def __init__(self, **kwargs):
            return None

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def get(self, url, *, params):
            requests.append(params.copy())
            if len(requests) <= 2:
                return FakeResponse()
            raise asyncio.CancelledError

    handled = 0

    async def fail_once(client, update):
        nonlocal handled
        handled += 1
        if handled == 1:
            raise httpx.ConnectError(
                "Temporary Telegram API failure.",
                request=httpx.Request("GET", "https://api.telegram.org/"),
            )

    async def no_wait(_seconds):
        return None

    monkeypatch.setattr(telegram.httpx, "AsyncClient", FakeClient)
    monkeypatch.setattr(telegram, "_handle_update", fail_once)
    monkeypatch.setattr(telegram.asyncio, "sleep", no_wait)

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(telegram.run_review_bot())

    assert handled == 2
    assert "offset" not in requests[0]
    assert "offset" not in requests[1]
    assert requests[2]["offset"] == 18


def test_broken_link_notification_is_sent_only_once(tmp_path, monkeypatch):
    async def run():
        database = Database(str(tmp_path / "directory.db"))
        monkeypatch.setattr(telegram, "database", database)
        monkeypatch.setattr(telegram.settings, "telegram_bot_token", "test-token")
        monkeypatch.setattr(telegram.settings, "telegram_review_chat_id", "-10042")
        monkeypatch.setattr(telegram.settings, "telegram_admin_ids", "123")
        await database.initialize()
        listing = _new_listing()
        await database.create_listing(listing)
        await database.review_listing(
            listing["id"],
            action="approve",
            score=None,
            score_note="",
            is_verified=False,
            checks={key: True for key in telegram.DEFAULT_CHECKS},
            adult=False,
            category="technology",
        )
        for _ in range(2):
            await database.record_link_health_check(
                listing["id"],
                {"reachable": False, "status_code": 404, "result": "http_error"},
                checked_at="2026-01-01T00:00:00+00:00",
            )

        requests = []

        async def fake_telegram_request(client, method, payload):
            requests.append((method, payload))
            return {"ok": True}

        monkeypatch.setattr(telegram, "_telegram_request", fake_telegram_request)
        assert await telegram.notify_link_health(listing)
        assert await telegram.notify_link_health(listing)
        assert len(requests) == 1
        assert "twice in a row" in requests[0][1]["text"]
        assert "Review this listing before removing it." in requests[0][1]["text"]

    asyncio.run(run())


def test_telegram_admin_submission_creates_pending_listing(tmp_path, monkeypatch):
    async def run():
        database = Database(str(tmp_path / "directory.db"))
        monkeypatch.setattr(telegram, "database", database)
        monkeypatch.setattr(telegram, "_admin_submission_drafts", {})
        monkeypatch.setattr(telegram.settings, "telegram_admin_ids", "123")
        monkeypatch.setattr(telegram.settings, "telegram_review_chat_id", "-10042")
        await database.initialize()
        replies = []

        async def fake_telegram_request(client, method, payload):
            replies.append(payload["text"])
            return {"ok": True}

        monkeypatch.setattr(telegram, "_telegram_request", fake_telegram_request)

        answers = [
            "/submit",
            "Telegram",
            "Group",
            "https://t.me/admin_submitted",
            "Admin submitted community",
            "A useful place to discuss technology.",
            "Technology",
            "EN",
            "yes",
        ]
        for message_id, text in enumerate(answers, start=1):
            await telegram._handle_admin_message(
                None,
                {
                    "from": {"id": 123},
                    "chat": {"id": -10042},
                    "message_id": message_id,
                    "text": text,
                },
            )

        listings, total = await database.list_listings(
            status="pending",
            adult_allowed=True,
        )
        assert total == 1
        assert listings[0]["platform"] == "telegram"
        assert listings[0]["url"] == "https://t.me/admin_submitted"
        assert listings[0]["category"] == "adult"
        assert listings[0]["language"] == "en"
        assert listings[0]["is_adult"] is True
        assert await database.pending_listing_notifications()
        assert "pending review" in replies[-1]

    asyncio.run(run())


def test_telegram_admin_submission_can_skip_optional_description(tmp_path, monkeypatch):
    async def run():
        database = Database(str(tmp_path / "directory.db"))
        monkeypatch.setattr(telegram, "database", database)
        monkeypatch.setattr(telegram, "_admin_submission_drafts", {})
        monkeypatch.setattr(telegram.settings, "telegram_admin_ids", "123")
        monkeypatch.setattr(telegram.settings, "telegram_review_chat_id", "-10042")
        await database.initialize()
        replies = []

        async def fake_telegram_request(client, method, payload):
            replies.append(payload["text"])
            return {"ok": True}

        monkeypatch.setattr(telegram, "_telegram_request", fake_telegram_request)
        answers = [
            "/submit",
            "Telegram",
            "Group",
            "https://t.me/admin_without_description",
            "Admin community",
            "skip",
            "Technology",
            "EN",
            "no",
        ]
        for message_id, text in enumerate(answers, start=1):
            await telegram._handle_admin_message(
                None,
                {
                    "from": {"id": 123},
                    "chat": {"id": -10042},
                    "message_id": message_id,
                    "text": text,
                },
            )

        listings, total = await database.list_listings(
            status="pending",
            adult_allowed=True,
        )
        assert total == 1
        assert listings[0]["description"] == ""
        assert "optional description" in replies[4]
        assert "pending review" in replies[-1]

    asyncio.run(run())


def test_telegram_admin_submission_accepts_no_for_adult_category(tmp_path, monkeypatch):
    async def run():
        database = Database(str(tmp_path / "directory.db"))
        monkeypatch.setattr(telegram, "database", database)
        monkeypatch.setattr(telegram, "_admin_submission_drafts", {})
        monkeypatch.setattr(telegram.settings, "telegram_admin_ids", "123")
        monkeypatch.setattr(telegram.settings, "telegram_review_chat_id", "-10042")
        await database.initialize()
        replies = []

        async def fake_telegram_request(client, method, payload):
            replies.append(payload["text"])
            return {"ok": True}

        monkeypatch.setattr(telegram, "_telegram_request", fake_telegram_request)
        answers = [
            "/submit",
            "Discord",
            "Server",
            "https://discord.gg/nonadult42",
            "A general community",
            "A place for general conversations and events.",
            "Adult",
            "en",
            "no",
        ]
        for message_id, text in enumerate(answers, start=1):
            await telegram._handle_admin_message(
                None,
                {
                    "from": {"id": 123},
                    "chat": {"id": -10042},
                    "message_id": message_id,
                    "text": text,
                },
            )

        listings, total = await database.list_listings(
            status="pending",
            adult_allowed=True,
        )
        assert total == 1
        assert listings[0]["category"] == "other"
        assert listings[0]["is_adult"] is False
        assert "Category changed from Adult (18+) to Other" in replies[-1]
        assert "pending review" in replies[-1]

    asyncio.run(run())


def test_telegram_admin_submission_rejects_unauthorized_user_and_can_cancel(
    monkeypatch,
):
    monkeypatch.setattr(telegram, "_admin_submission_drafts", {})
    monkeypatch.setattr(telegram.settings, "telegram_admin_ids", "123")
    monkeypatch.setattr(telegram.settings, "telegram_review_chat_id", "-10042")
    replies = []

    async def fake_telegram_request(client, method, payload):
        replies.append(payload["text"])
        return {"ok": True}

    monkeypatch.setattr(telegram, "_telegram_request", fake_telegram_request)

    async def send_message(sender_id, chat_id, text):
        await telegram._handle_admin_message(
            None,
            {
                "from": {"id": sender_id},
                "chat": {"id": chat_id},
                "message_id": 8,
                "text": text,
            },
        )

    async def run():
        await send_message(456, -10042, "/submit")
        await send_message(123, -10043, "/submit")
        assert replies == []
        await send_message(123, -10042, "/submit")
        await send_message(123, -10042, "/cancel")
        await send_message(123, -10042, "telegram")

    asyncio.run(run())

    assert replies[-1] == "Submission cancelled."
    assert len(replies) == 2
    assert telegram._admin_submission_drafts == {}


def test_telegram_admin_submission_retries_invalid_link_and_reports_duplicates(
    tmp_path,
    monkeypatch,
):
    async def run():
        database = Database(str(tmp_path / "directory.db"))
        monkeypatch.setattr(telegram, "database", database)
        monkeypatch.setattr(telegram, "_admin_submission_drafts", {})
        monkeypatch.setattr(telegram.settings, "telegram_admin_ids", "123")
        monkeypatch.setattr(telegram.settings, "telegram_review_chat_id", "-10042")
        await database.initialize()
        await database.create_listing(_new_listing())
        replies = []

        async def fake_telegram_request(client, method, payload):
            replies.append(payload["text"])
            return {"ok": True}

        monkeypatch.setattr(telegram, "_telegram_request", fake_telegram_request)
        answers = [
            "/submit",
            "telegram",
            "group",
            "https://example.com/not-a-telegram-link",
            "https://t.me/community_name",
            "A duplicate community",
            "A duplicate description.",
            "technology",
            "en",
            "no",
        ]
        for message_id, text in enumerate(answers, start=1):
            await telegram._handle_admin_message(
                None,
                {
                    "from": {"id": 123},
                    "chat": {"id": -10042},
                    "message_id": message_id,
                    "text": text,
                },
            )

        listings, total = await database.list_listings(
            status="pending",
            adult_allowed=True,
        )
        assert total == 1
        assert "does not match a supported public platform link" in replies[3]
        assert replies[-1] == "That link has already been submitted."

    asyncio.run(run())
