import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from app import link_health
from app.catalog import DEFAULT_CHECKS
from app.database import Database


def _listing():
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


async def _approved_database(path):
    database = Database(str(path))
    await database.initialize()
    listing = _listing()
    await database.create_listing(listing)
    await database.review_listing(
        listing["id"],
        action="approve",
        score=None,
        score_note="",
        is_verified=False,
        checks={key: True for key in DEFAULT_CHECKS},
        adult=False,
        category="technology",
    )
    return database, listing


def test_health_requires_consecutive_definitive_failures_and_recovers(tmp_path):
    async def run():
        database, listing = await _approved_database(tmp_path / "directory.db")
        listing_id = listing["id"]
        timestamp = "2026-01-01T00:00:00+00:00"

        await database.record_link_health_check(
            listing_id,
            {"reachable": True, "status_code": 200, "result": "responded"},
            checked_at=timestamp,
        )
        first_failure = await database.record_link_health_check(
            listing_id,
            {"reachable": False, "status_code": 404, "result": "http_error"},
            checked_at=timestamp,
        )
        assert first_failure["link_health"] == "healthy"
        assert first_failure["link_failure_count"] == 1

        temporary_failure = await database.record_link_health_check(
            listing_id,
            {
                "reachable": False,
                "status_code": 0,
                "result": "temporarily_unavailable",
            },
            checked_at=timestamp,
        )
        assert temporary_failure["link_health"] == "healthy"
        assert temporary_failure["link_failure_count"] == 0

        await database.record_link_health_check(
            listing_id,
            {"reachable": False, "status_code": 410, "result": "http_error"},
            checked_at=timestamp,
        )
        broken = await database.record_link_health_check(
            listing_id,
            {"reachable": False, "status_code": 404, "result": "http_error"},
            checked_at=timestamp,
        )
        assert broken["link_health"] == "broken"
        assert broken["link_failure_count"] == 2
        assert [item["id"] for item in await database.pending_link_health_notifications()] == [
            listing_id
        ]

        await database.mark_link_health_notified(listing_id)
        assert await database.pending_link_health_notifications() == []
        recovered = await database.record_link_health_check(
            listing_id,
            {"reachable": True, "status_code": 200, "result": "responded"},
            checked_at=timestamp,
        )
        assert recovered["link_health"] == "healthy"
        assert recovered["link_failure_count"] == 0
        assert recovered["link_health_notified_at"] is None
        assert await database.pending_link_health_notifications() == []

    asyncio.run(run())


def test_long_broken_listing_is_deleted_with_dependent_data(tmp_path):
    async def run():
        database, listing = await _approved_database(tmp_path / "directory.db")
        listing_id = listing["id"]
        broken_at = datetime(2026, 1, 1, tzinfo=timezone.utc)
        checked_at = broken_at.isoformat(timespec="seconds")
        failure = {"reachable": False, "status_code": 404, "result": "http_error"}
        await database.record_link_health_check(
            listing_id, failure, checked_at=checked_at
        )
        broken = await database.record_link_health_check(
            listing_id,
            {"reachable": False, "status_code": 410, "result": "http_error"},
            checked_at=checked_at,
        )
        assert broken["link_health"] == "broken"
        assert broken["link_broken_since"] == checked_at

        async with database.connect() as db:
            await db.execute(
                """
                INSERT INTO listing_invite_opens (listing_id, opened_on, open_count)
                VALUES (?, '2026-01-01', 3)
                """,
                (listing_id,),
            )
            await db.execute(
                """
                INSERT INTO listing_reports (id, listing_id, reason, created_at)
                VALUES ('report-id', ?, 'broken', ?)
                """,
                (listing_id, checked_at),
            )
            await db.execute(
                """
                INSERT INTO audit_events (listing_id, action, details_json, created_at)
                VALUES (?, 'reviewed', '{}', ?)
                """,
                (listing_id, checked_at),
            )
            await db.commit()

        expires_at = broken_at + timedelta(days=30)
        confirmed_after = expires_at - timedelta(days=1)
        assert await database.delete_stale_broken_listings(
            broken_before=expires_at.isoformat(timespec="seconds"),
            confirmed_after=confirmed_after.isoformat(timespec="seconds"),
        ) == 0

        await database.record_link_health_check(
            listing_id,
            failure,
            checked_at=expires_at.isoformat(timespec="seconds"),
        )
        assert await database.delete_stale_broken_listings(
            broken_before=expires_at.isoformat(timespec="seconds"),
            confirmed_after=confirmed_after.isoformat(timespec="seconds"),
        ) == 1
        assert await database.get_listing(listing_id) is None
        async with database.connect() as db:
            for table in (
                "listing_reports",
                "audit_events",
                "listing_invite_opens",
            ):
                count = await (await db.execute(
                    f"SELECT COUNT(*) FROM {table} WHERE listing_id = ?",
                    (listing_id,),
                )).fetchone()
                assert count[0] == 0

    asyncio.run(run())


def test_link_health_worker_checks_and_records_candidates(tmp_path, monkeypatch):
    async def run():
        database, listing = await _approved_database(tmp_path / "directory.db")
        checked = []

        async def fake_check_link(link):
            checked.append(link.url)
            return {
                "reachable": False,
                "status_code": 404,
                "result": "http_error",
            }

        async def stop_worker(_seconds):
            raise asyncio.CancelledError

        monkeypatch.setattr(link_health, "check_link_reachability", fake_check_link)
        monkeypatch.setattr(link_health.asyncio, "sleep", stop_worker)

        with pytest.raises(asyncio.CancelledError):
            await link_health.link_health_worker(database)

        updated = await database.get_listing(listing["id"])
        assert checked == [listing["url"]]
        assert updated["link_failure_count"] == 1
        assert updated["link_health"] == "unknown"

    asyncio.run(run())


def test_link_health_worker_continues_after_a_listing_storage_error(tmp_path, monkeypatch):
    async def run():
        database, first = await _approved_database(tmp_path / "directory.db")
        second = _listing()
        second.update(
            id="abcdef12-1234-1234-1234-123456789abc",
            url="https://t.me/another_community",
        )
        await database.create_listing(second)
        await database.review_listing(
            second["id"],
            action="approve",
            score=None,
            score_note="",
            is_verified=False,
            checks={key: True for key in DEFAULT_CHECKS},
            adult=False,
            category="technology",
        )
        checked = []
        original_record = database.record_link_health_check

        async def fake_check_link(link):
            checked.append(link.url)
            return {
                "reachable": False,
                "status_code": 404,
                "result": "http_error",
            }

        async def fail_first_record(listing_id, result, *, checked_at):
            if listing_id == first["id"]:
                raise RuntimeError("Temporary storage error.")
            return await original_record(listing_id, result, checked_at=checked_at)

        async def stop_worker(_seconds):
            raise asyncio.CancelledError

        monkeypatch.setattr(link_health, "check_link_reachability", fake_check_link)
        monkeypatch.setattr(database, "record_link_health_check", fail_first_record)
        monkeypatch.setattr(link_health.asyncio, "sleep", stop_worker)

        with pytest.raises(asyncio.CancelledError):
            await link_health.link_health_worker(database)

        assert set(checked) == {first["url"], second["url"]}
        assert (await database.get_listing(second["id"]))["link_failure_count"] == 1

    asyncio.run(run())
