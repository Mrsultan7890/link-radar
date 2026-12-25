import asyncio

import pytest
from fastapi.testclient import TestClient

import app.main as main
from app.catalog import DEFAULT_CHECKS
from app.database import SQLITE_RESERVE_BYTES, Database, StorageLimitError


def _submission(**overrides):
    payload = {
        "platform": "telegram",
        "kind": "group",
        "category": "technology",
        "language": "en",
        "url": "https://t.me/community_name",
        "title": "A useful community",
        "description": "A place to discuss useful technology.",
    }
    payload.update(overrides)
    return payload


def test_submissions_remain_private_until_approved(tmp_path, monkeypatch):
    database = Database(str(tmp_path / "directory.db"))
    monkeypatch.setattr(main, "database", database)
    monkeypatch.setattr(main, "_submission_windows", {})
    with TestClient(main.app) as client:
        response = client.post("/api/submissions", json=_submission())
        assert response.status_code == 202
        listing_id = response.json()["id"]
        duplicate = client.post("/api/submissions", json=_submission())
        assert duplicate.status_code == 409
        assert client.get("/api/listings").json()["items"] == []
        assert (client.get(f"/api/listings/{listing_id}")).status_code == 404

    assert asyncio.run(database.get_listing(listing_id))["status"] == "pending"


def test_adult_listings_are_hidden_until_cookie_confirmation(tmp_path, monkeypatch):
    database = Database(str(tmp_path / "directory.db"))
    monkeypatch.setattr(main, "database", database)
    monkeypatch.setattr(main, "_submission_windows", {})
    with TestClient(main.app) as client:
        response = client.post(
            "/api/submissions",
            json=_submission(category="adult", is_adult=True, url="https://t.me/adult_club"),
        )
        assert response.status_code == 202
        listing_id = response.json()["id"]
    checks = {key: True for key in DEFAULT_CHECKS}
    asyncio.run(
        database.review_listing(
            listing_id,
            action="approve",
            score=82,
            score_note="Clear description and active moderation.",
            is_verified=True,
            checks=checks,
            adult=True,
            category="adult",
        )
    )
    with TestClient(main.app) as client:
        assert client.get("/api/listings?category=adult").json()["items"] == []
        assert client.post("/api/adult/confirm", json={"confirmed": True}).json() == {
            "adult_access": True
        }
        response = client.get("/api/listings?category=adult")
        assert response.json()["items"][0]["id"] == listing_id
        assert response.json()["items"][0]["score"] == 82


def test_reports_are_created_only_for_published_listings(tmp_path, monkeypatch):
    database = Database(str(tmp_path / "directory.db"))
    monkeypatch.setattr(main, "database", database)
    monkeypatch.setattr(main, "_submission_windows", {})
    with TestClient(main.app) as client:
        pending = client.post("/api/submissions", json=_submission()).json()
        denied = client.post(
            "/api/reports",
            json={"listing_id": pending["id"], "reason": "spam"},
        )
        assert denied.status_code == 404

    checks = {key: True for key in DEFAULT_CHECKS}
    asyncio.run(
        database.review_listing(
            pending["id"],
            action="approve",
            score=None,
            score_note="",
            is_verified=False,
            checks=checks,
            adult=False,
            category="technology",
        )
    )
    with TestClient(main.app) as client:
        report = client.post(
            "/api/reports",
            json={
                "listing_id": pending["id"],
                "reason": "spam",
                "details": "This looks like an impersonation.",
            },
        )
        assert report.status_code == 202
        assert report.json()["status"] == "open"


def test_category_changes_reset_verification_check(tmp_path):
    database = Database(str(tmp_path / "directory.db"))
    item = _submission()
    item.update(
        id="12345678-1234-1234-1234-123456789abc",
        host="t.me",
        is_adult=False,
    )
    asyncio.run(database.initialize())
    asyncio.run(database.create_listing(item))
    updated = asyncio.run(
        database.update_telegram_progress(
            item["id"],
            action="category_updated",
            category="gaming",
        )
    )
    assert updated["checks"]["category_correct"] is False
    assert updated["is_verified"] is False


def test_storage_limit_fails_explicitly(tmp_path):
    database = Database(str(tmp_path / "directory.db"))
    item = _submission()
    item.update(
        id="12345678-1234-1234-1234-123456789abc",
        host="t.me",
        is_adult=False,
    )
    asyncio.run(database.initialize())
    database.max_bytes = database.storage_bytes() + SQLITE_RESERVE_BYTES
    with pytest.raises(StorageLimitError):
        asyncio.run(database.create_listing(item))


def test_no_web_admin_routes_are_registered():
    assert not any("/admin" in route.path for route in main.app.routes)


def test_request_body_limit_rejects_oversized_payload(tmp_path, monkeypatch):
    database = Database(str(tmp_path / "directory.db"))
    monkeypatch.setattr(main, "database", database)
    with TestClient(main.app) as client:
        response = client.post(
            "/api/adult/confirm",
            content=b"x" * (main.settings.request_body_max_bytes + 1),
            headers={"content-type": "application/json"},
        )
    assert response.status_code == 413
