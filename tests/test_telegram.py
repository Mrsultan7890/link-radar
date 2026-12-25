import asyncio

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
