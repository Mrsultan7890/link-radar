import asyncio
import json
import re
import sqlite3
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

import app.main as main
from app.catalog import DEFAULT_CHECKS
from app.database import SQLITE_RESERVE_BYTES, SCHEMA, Database, StorageLimitError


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


def test_favicon_and_localization_are_available_on_every_html_page():
    paths = [
        "/",
        "/about",
        "/privacy",
        "/terms",
        "/guidelines",
        *(f"/{platform}" for platform in main.PLATFORM_PAGE_CONTENT),
        *(f"/guides/{slug}" for slug in main.GUIDE_SLUGS),
    ]
    with TestClient(main.app) as client:
        for path in paths:
            response = client.get(path)
            assert response.status_code == 200
            assert (
                '<link rel="icon" type="image/svg+xml" href="/static/favicon.svg">'
                in response.text
            )
            assert '<script src="/static/i18n.js" defer></script>' in response.text

        icon = client.get("/static/favicon.svg")
        assert icon.status_code == 200
        assert icon.headers["content-type"].startswith("image/svg+xml")
        assert b"<svg" in icon.content
        localization = client.get("/static/i18n.js")
        assert localization.status_code == 200
        assert b"gather_ui_language" in localization.content
        assert b'<option value="auto">' in localization.content
        assert all(
            f'<option value="{locale}">'.encode() in localization.content
            for locale in ("es", "pt", "ru")
        )

        source = localization.content.decode()
        dictionary = source.split("const hindi = {", 1)[1].split("\n  };", 1)[0]
        keys = [
            json.loads(key)
            for key in re.findall(r"^    (\"(?:[^\"\\]|\\.)*\"):", dictionary, re.M)
        ]
        assert not any(key.isdigit() for key in keys)
        expected_entries = len(keys)
        expected_headlines = {
            "es": "Encuentra tu próxima",
            "pt": "Encontre sua próxima",
            "ru": "Найдите следующее",
        }
        expected_new_today = {
            "es": "Nuevos hoy",
            "pt": "Novos hoje",
            "ru": "Добавлены сегодня",
        }
        for locale in ("es", "pt", "ru"):
            translations = client.get(f"/static/locales/{locale}.json")
            assert translations.status_code == 200
            values = json.loads(translations.content)
            assert len(values) == expected_entries
            assert all(isinstance(value, str) and value for value in values)
            assert values[keys.index("Find your next")] == expected_headlines[locale]
            assert values[keys.index("New today")] == expected_new_today[locale]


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


def test_public_submission_description_is_optional_and_still_limited(tmp_path, monkeypatch):
    database = Database(str(tmp_path / "directory.db"))
    monkeypatch.setattr(main, "database", database)
    monkeypatch.setattr(main, "_submission_windows", {})

    payload = _submission()
    payload.pop("description")
    with TestClient(main.app) as client:
        home = client.get("/")
        response = client.post("/api/submissions", json=payload)
        too_long = client.post(
            "/api/submissions",
            json=_submission(
                url="https://t.me/too_long_description",
                description="x" * 281,
            ),
        )

    description_field = home.text.split(
        '<textarea name="description"', 1
    )[1].split("</textarea>", 1)[0]
    assert "required" not in description_field
    assert "minlength" not in description_field
    assert 'maxlength="280"' in description_field
    assert response.status_code == 202
    assert asyncio.run(database.get_listing(response.json()["id"]))["description"] == ""
    assert too_long.status_code == 422


def test_listing_detail_page_uses_detail_template_and_rejects_invalid_ids():
    listing_id = "12345678-1234-1234-1234-123456789abc"
    with TestClient(main.app) as client:
        page = client.get(f"/listing/{listing_id}")
        invalid = client.get("/listing/not-a-listing-id")

    assert page.status_code == 200
    assert f'href="{main._canonical_url(f"/listing/{listing_id}")}"' in page.text
    assert "/static/listing.js" in page.text
    assert (
        f'data-smartlink-url="{main.ADSTERRA_SMARTLINK_URL}"'
        in page.text
    )
    assert invalid.status_code == 404


def test_healthz_accepts_get_and_head_requests():
    with TestClient(main.app) as client:
        get_response = client.get("/healthz")
        head_response = client.head("/healthz")

    assert get_response.status_code == 200
    assert get_response.json() == {"status": "ok"}
    assert head_response.status_code == 200
    assert head_response.content == b""


def test_adsterra_socialbar_is_loaded_on_directory_and_detail_pages():
    socialbar_src = "https://brijmohan.org/14/eec870765af28d653545278244a03e7b"
    popunder_src = "https://ahuramazda.org/1/d9d1299517f0b4640539b527d8345a0d"
    with TestClient(main.app) as client:
        directory_page = client.get("/")
        detail_page = client.get(
            "/listing/12345678-1234-1234-1234-123456789abc"
        )

    for page in (directory_page, detail_page):
        assert page.status_code == 200
        assert f'<script data-cfasync="false" src="{socialbar_src}"></script>' in page.text
        assert popunder_src not in page.text


def test_platform_logo_assets_are_available():
    platforms = ("telegram", "whatsapp", "discord", "signal")
    with TestClient(main.app) as client:
        for platform in platforms:
            response = client.get(f"/static/platforms/{platform}.svg")
            assert response.status_code == 200
            assert b"<svg" in response.content

        home = client.get("/")

    assert "The community directory" in home.text
    assert 'id="directory-community-total"' in home.text
    assert "Explore the directory." in home.text


def test_adult_listings_join_everything_after_cookie_confirmation(tmp_path, monkeypatch):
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
        assert client.get("/api/listings").json()["items"] == []
        assert client.get("/api/listings?category=adult").json()["items"] == []
        assert client.post("/api/adult/confirm", json={"confirmed": True}).json() == {
            "adult_access": True
        }
        everything = client.get("/api/listings")
        assert everything.json()["items"][0]["id"] == listing_id
        response = client.get("/api/listings?category=adult")
        assert response.json()["items"][0]["id"] == listing_id
        assert response.json()["items"][0]["score"] == 82


def test_language_filter_hides_adult_only_languages_until_confirmation(tmp_path, monkeypatch):
    database = Database(str(tmp_path / "directory.db"))
    monkeypatch.setattr(main, "database", database)
    monkeypatch.setattr(main, "_submission_windows", {})
    with TestClient(main.app) as client:
        public = client.post("/api/submissions", json=_submission()).json()
        adult = client.post(
            "/api/submissions",
            json=_submission(
                category="adult",
                is_adult=True,
                language="hi",
                url="https://t.me/adult_club",
            ),
        ).json()

    checks = {key: True for key in DEFAULT_CHECKS}
    for listing, is_adult, category in (
        (public, False, "technology"),
        (adult, True, "adult"),
    ):
        asyncio.run(
            database.review_listing(
                listing["id"],
                action="approve",
                score=None,
                score_note="",
                is_verified=False,
                checks=checks,
                adult=is_adult,
                category=category,
            )
        )

    with TestClient(main.app) as client:
        assert client.get("/api/languages").json() == {"languages": ["en"]}
        assert client.get("/api/listings?language=hi").json()["items"] == []
        client.post("/api/adult/confirm", json={"confirmed": True})
        assert client.get("/api/languages").json() == {"languages": ["en", "hi"]}
        adult_results = client.get("/api/listings?language=hi").json()["items"]
        assert [item["id"] for item in adult_results] == [adult["id"]]


def test_invite_opens_are_counted_and_can_sort_by_recent_popularity(tmp_path, monkeypatch):
    database = Database(str(tmp_path / "directory.db"))
    monkeypatch.setattr(main, "database", database)
    monkeypatch.setattr(main, "_submission_windows", {})
    with TestClient(main.app) as client:
        first = client.post("/api/submissions", json=_submission()).json()
        second = client.post(
            "/api/submissions",
            json=_submission(
                url="https://t.me/another_community",
                title="Another community",
            ),
        ).json()
        assert client.post(
            f"/api/listings/{first['id']}/invite-open"
        ).status_code == 404

    checks = {key: True for key in DEFAULT_CHECKS}
    for listing in (first, second):
        asyncio.run(
            database.review_listing(
                listing["id"],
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
        assert client.post(
            f"/api/listings/{first['id']}/invite-open"
        ).json() == {"invite_opens_7d": 1}
        assert client.post(
            f"/api/listings/{first['id']}/invite-open"
        ).json() == {"invite_opens_7d": 2}
        assert client.post(
            f"/api/listings/{second['id']}/invite-open"
        ).json() == {"invite_opens_7d": 1}

        popular = client.get("/api/listings?sort=popular").json()["items"]
        default = client.get("/api/listings").json()["items"]
        assert [item["id"] for item in popular[:2]] == [first["id"], second["id"]]
        assert [item["invite_opens_7d"] for item in popular[:2]] == [2, 1]
        assert [item["id"] for item in default[:2]] == [first["id"], second["id"]]
        assert client.get(f"/api/listings/{first['id']}").json()["invite_opens_7d"] == 2


def test_period_filters_apply_to_home_api_and_platform_pages(tmp_path, monkeypatch):
    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 10, 14, 12, tzinfo=timezone.utc)

    monkeypatch.setattr(main, "datetime", FrozenDateTime)
    database = Database(str(tmp_path / "directory.db"))
    monkeypatch.setattr(main, "database", database)
    items = [
        {
            "id": f"00000000-0000-0000-0000-{index + 1:012d}",
            "platform": "telegram",
            "kind": "group",
            "category": "technology",
            "language": "en",
            "url": f"https://t.me/period_filter_{index}",
            "host": "t.me",
            "title": f"Period filter {index}",
            "description": "A recent community for testing time filters.",
            "is_adult": False,
        }
        for index in range(4)
    ]
    timestamps = [
        datetime(2026, 10, 14, 11, tzinfo=timezone.utc),
        datetime(2026, 10, 13, 11, tzinfo=timezone.utc),
        datetime(2026, 10, 11, 11, tzinfo=timezone.utc),
        datetime(2026, 9, 30, 11, tzinfo=timezone.utc),
    ]

    async def create_listings():
        await database.initialize()
        for item in items:
            await database.create_listing(item)
            await database.review_listing(
                item["id"],
                action="approve",
                score=None,
                score_note="",
                is_verified=False,
                checks={key: True for key in DEFAULT_CHECKS},
                adult=False,
                category="technology",
            )
        async with database.connect() as db:
            await db.executemany(
                "UPDATE listings SET submitted_at = ? WHERE id = ?",
                [
                    (timestamp.isoformat(timespec="seconds"), item["id"])
                    for item, timestamp in zip(items, timestamps, strict=True)
                ],
            )
            await db.commit()

    asyncio.run(create_listings())
    with TestClient(main.app) as client:
        today = client.get("/api/listings?period=today").json()["items"]
        week = client.get("/api/listings?period=week").json()["items"]
        month = client.get("/api/listings?period=month").json()["items"]
        popular = client.get("/api/listings?sort=popular").json()["items"]
        today_platform = client.get("/telegram?period=today")
        home = client.get("/")

    assert [item["id"] for item in today] == [items[0]["id"]]
    assert [item["id"] for item in week] == [items[0]["id"], items[1]["id"]]
    assert [item["id"] for item in month] == [
        items[0]["id"],
        items[1]["id"],
        items[2]["id"],
    ]
    assert {item["id"] for item in popular} == {item["id"] for item in items}
    assert "Period filter 0" in today_platform.text
    assert "Period filter 1" not in today_platform.text
    assert 'href="/telegram?period=month"' in today_platform.text
    assert 'href="/?platform=telegram&period=today#discover"' in today_platform.text
    assert 'id="period-filters"' in home.text


def test_confirmed_broken_links_are_hidden_and_recoverable(tmp_path, monkeypatch):
    database = Database(str(tmp_path / "directory.db"))
    monkeypatch.setattr(main, "database", database)
    monkeypatch.setattr(main, "_submission_windows", {})

    with TestClient(main.app) as client:
        submitted = client.post("/api/submissions", json=_submission())
        listing_id = submitted.json()["id"]
        asyncio.run(
            database.review_listing(
                listing_id,
                action="approve",
                score=None,
                score_note="",
                is_verified=False,
                checks={key: True for key in DEFAULT_CHECKS},
                adult=False,
                category="technology",
            )
        )

        assert [item["id"] for item in client.get("/api/listings").json()["items"]] == [
            listing_id
        ]
        asyncio.run(
            database.record_link_health_check(
                listing_id,
                {"reachable": False, "status_code": 404, "result": "http_error"},
                checked_at="2027-01-01T00:00:00+00:00",
            )
        )
        assert [item["id"] for item in client.get("/api/listings").json()["items"]] == [
            listing_id
        ]

        asyncio.run(
            database.record_link_health_check(
                listing_id,
                {"reachable": False, "status_code": 410, "result": "http_error"},
                checked_at="2027-01-02T00:00:00+00:00",
            )
        )
        assert client.get("/api/listings").json()["items"] == []
        assert client.get(f"/api/listings/{listing_id}").status_code == 404
        assert client.post(
            f"/api/listings/{listing_id}/invite-open"
        ).status_code == 404
        retained = asyncio.run(database.get_listing(listing_id))
        assert retained["status"] == "approved"
        assert retained["link_health"] == "broken"

        asyncio.run(
            database.record_link_health_check(
                listing_id,
                {"reachable": True, "status_code": 200, "result": "responded"},
                checked_at="2027-01-03T00:00:00+00:00",
            )
        )
        assert [item["id"] for item in client.get("/api/listings").json()["items"]] == [
            listing_id
        ]


def test_adult_invite_opens_require_adult_confirmation(tmp_path, monkeypatch):
    database = Database(str(tmp_path / "directory.db"))
    monkeypatch.setattr(main, "database", database)
    monkeypatch.setattr(main, "_submission_windows", {})
    with TestClient(main.app) as client:
        submitted = client.post(
            "/api/submissions",
            json=_submission(
                category="adult",
                is_adult=True,
                url="https://t.me/adult_club",
            ),
        ).json()

    checks = {key: True for key in DEFAULT_CHECKS}
    asyncio.run(
        database.review_listing(
            submitted["id"],
            action="approve",
            score=None,
            score_note="",
            is_verified=False,
            checks=checks,
            adult=True,
            category="adult",
        )
    )
    with TestClient(main.app) as client:
        response = client.post(f"/api/listings/{submitted['id']}/invite-open")
        assert response.status_code == 404
        stored_listing = asyncio.run(database.get_listing(submitted["id"]))
        assert stored_listing["invite_opens_7d"] == 0

        client.post("/api/adult/confirm", json={"confirmed": True})
        assert client.post(
            f"/api/listings/{submitted['id']}/invite-open"
        ).json() == {"invite_opens_7d": 1}


def test_public_listing_includes_only_allowlisted_preview_urls(tmp_path, monkeypatch):
    database = Database(str(tmp_path / "directory.db"))
    monkeypatch.setattr(main, "database", database)
    monkeypatch.setattr(main, "_submission_windows", {})
    with TestClient(main.app) as client:
        submitted = client.post("/api/submissions", json=_submission()).json()
    checks = {key: True for key in DEFAULT_CHECKS}
    asyncio.run(
        database.review_listing(
            submitted["id"],
            action="approve",
            score=None,
            score_note="",
            is_verified=False,
            checks=checks,
            adult=False,
            category="technology",
        )
    )
    asyncio.run(
        database.set_listing_preview(
            submitted["id"],
            image_url="https://cdn5.telesco.pe/file/community.jpg",
            checked_at="2026-01-01T00:00:00+00:00",
        )
    )
    with TestClient(main.app) as client:
        listing = client.get("/api/listings").json()["items"][0]
        assert listing["preview_image_url"] == "https://cdn5.telesco.pe/file/community.jpg"

    asyncio.run(
        database.set_listing_preview(
            submitted["id"],
            image_url="https://attacker.example/tracker.jpg",
            checked_at="2026-01-02T00:00:00+00:00",
        )
    )
    with TestClient(main.app) as client:
        listing = client.get("/api/listings").json()["items"][0]
        assert listing["preview_image_url"] is None


def test_existing_database_migrates_preview_and_invite_open_storage(tmp_path):
    database_path = tmp_path / "directory.db"
    old_schema = SCHEMA.replace(
        """CREATE TABLE IF NOT EXISTS listing_invite_opens (
    listing_id TEXT NOT NULL,
    opened_on TEXT NOT NULL,
    open_count INTEGER NOT NULL DEFAULT 0 CHECK (open_count >= 0),
    PRIMARY KEY (listing_id, opened_on),
    FOREIGN KEY(listing_id) REFERENCES listings(id)
);
CREATE INDEX IF NOT EXISTS invite_opens_day_idx
    ON listing_invite_opens(opened_on);
""",
        "",
    )
    old_schema = old_schema.replace(
        "    telegram_notified_at TEXT,\n"
        "    preview_image_url TEXT,\n"
        "    preview_checked_at TEXT,\n"
        "    link_checked_at TEXT,\n"
        "    link_health TEXT NOT NULL DEFAULT 'unknown'\n"
        "        CHECK (link_health IN ('unknown', 'healthy', 'broken')),\n"
        "    link_failure_count INTEGER NOT NULL DEFAULT 0 CHECK (link_failure_count >= 0),\n"
        "    link_health_notified_at TEXT,\n"
        "    link_broken_since TEXT\n",
        "    telegram_notified_at TEXT\n",
    )
    with sqlite3.connect(database_path) as connection:
        connection.executescript(old_schema)

    database = Database(str(database_path))
    asyncio.run(database.initialize())

    with sqlite3.connect(database_path) as connection:
        columns = {
            row[1]
            for row in connection.execute("PRAGMA table_info(listings)").fetchall()
        }
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
    assert {
        "preview_image_url",
        "preview_checked_at",
        "link_checked_at",
        "link_health",
        "link_failure_count",
        "link_health_notified_at",
        "link_broken_since",
    } <= columns
    assert "listing_invite_opens" in tables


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
