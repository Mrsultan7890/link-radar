import asyncio
import json
import os
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Any

import aiosqlite

from app.catalog import DEFAULT_CHECKS
from app.config import settings

SQLITE_RESERVE_BYTES = 2 * 1024 * 1024
AUDIT_RETENTION_DAYS = 30
MAX_AUDIT_ROWS = 5_000
MAX_OPEN_REPORTS = 5_000

SCHEMA = """
CREATE TABLE IF NOT EXISTS listings (
    id TEXT PRIMARY KEY,
    platform TEXT NOT NULL,
    kind TEXT NOT NULL,
    category TEXT NOT NULL,
    language TEXT NOT NULL,
    url TEXT NOT NULL UNIQUE,
    host TEXT NOT NULL,
    title TEXT NOT NULL,
    description TEXT NOT NULL,
    is_adult INTEGER NOT NULL DEFAULT 0 CHECK (is_adult IN (0, 1)),
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'approved', 'rejected')),
    score INTEGER CHECK (score IS NULL OR score BETWEEN 0 AND 100),
    score_note TEXT NOT NULL DEFAULT '',
    is_verified INTEGER NOT NULL DEFAULT 0 CHECK (is_verified IN (0, 1)),
    checks_json TEXT NOT NULL,
    submitted_at TEXT NOT NULL,
    reviewed_at TEXT,
    telegram_notified_at TEXT,
    preview_image_url TEXT,
    preview_checked_at TEXT,
    link_checked_at TEXT,
    link_health TEXT NOT NULL DEFAULT 'unknown'
        CHECK (link_health IN ('unknown', 'healthy', 'broken')),
    link_failure_count INTEGER NOT NULL DEFAULT 0 CHECK (link_failure_count >= 0),
    link_health_notified_at TEXT,
    link_broken_since TEXT
);
CREATE INDEX IF NOT EXISTS listings_public_idx
    ON listings(status, is_adult, category, platform, submitted_at DESC);
CREATE INDEX IF NOT EXISTS listings_pending_idx
    ON listings(status, submitted_at ASC);
CREATE TABLE IF NOT EXISTS listing_invite_opens (
    listing_id TEXT NOT NULL,
    opened_on TEXT NOT NULL,
    open_count INTEGER NOT NULL DEFAULT 0 CHECK (open_count >= 0),
    PRIMARY KEY (listing_id, opened_on),
    FOREIGN KEY(listing_id) REFERENCES listings(id)
);
CREATE INDEX IF NOT EXISTS invite_opens_day_idx
    ON listing_invite_opens(opened_on);
CREATE TABLE IF NOT EXISTS audit_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    listing_id TEXT NOT NULL,
    action TEXT NOT NULL,
    details_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY(listing_id) REFERENCES listings(id)
);
CREATE INDEX IF NOT EXISTS audit_created_idx ON audit_events(created_at);
CREATE TABLE IF NOT EXISTS listing_reports (
    id TEXT PRIMARY KEY,
    listing_id TEXT NOT NULL,
    reason TEXT NOT NULL,
    details TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'resolved')),
    created_at TEXT NOT NULL,
    resolved_at TEXT,
    telegram_notified_at TEXT,
    FOREIGN KEY(listing_id) REFERENCES listings(id)
);
CREATE INDEX IF NOT EXISTS reports_status_idx
    ON listing_reports(status, created_at DESC);
"""


class StorageLimitError(RuntimeError):
    pass


class ListingNotFoundError(LookupError):
    pass


class ReportNotFoundError(LookupError):
    pass


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Database:
    def __init__(
        self,
        path: str | None = None,
        max_bytes: int | None = None,
        soft_limit_ratio: float | None = None,
    ):
        self.path = path or settings.database_path
        self.max_bytes = max_bytes or settings.database_max_bytes
        self.soft_limit_ratio = soft_limit_ratio or settings.database_soft_limit_ratio
        self._write_lock = asyncio.Lock()
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)

    @asynccontextmanager
    async def connect(self, *, configure_journal_mode: bool = False):
        async with aiosqlite.connect(self.path, timeout=3) as db:
            db.row_factory = aiosqlite.Row
            await db.execute("PRAGMA busy_timeout=3000")
            if configure_journal_mode:
                await db.execute("PRAGMA journal_mode=WAL")
            await db.execute("PRAGMA foreign_keys=ON")
            await db.execute("PRAGMA journal_size_limit=4194304")
            max_database_bytes = max(1, self.max_bytes - SQLITE_RESERVE_BYTES)
            await db.execute(
                f"PRAGMA max_page_count={max_database_bytes // 4096}"
            )
            yield db

    def storage_bytes(self) -> int:
        return sum(
            os.path.getsize(path)
            for path in (self.path, f"{self.path}-wal", f"{self.path}-shm")
            if os.path.exists(path)
        )

    def storage_metrics(self) -> dict[str, Any]:
        size = self.storage_bytes()
        return {
            "size_bytes": size,
            "max_bytes": self.max_bytes,
            "used_percent": round(size * 100 / self.max_bytes, 2),
            "soft_limit_reached": size >= self.max_bytes * self.soft_limit_ratio,
        }

    async def initialize(self) -> None:
        async with self.connect(configure_journal_mode=True) as db:
            await db.executescript(SCHEMA)
            listing_columns = {
                row["name"]
                for row in await (await db.execute("PRAGMA table_info(listings)")).fetchall()
            }
            if "telegram_notified_at" not in listing_columns:
                await db.execute("ALTER TABLE listings ADD COLUMN telegram_notified_at TEXT")
            if "preview_image_url" not in listing_columns:
                await db.execute("ALTER TABLE listings ADD COLUMN preview_image_url TEXT")
            if "preview_checked_at" not in listing_columns:
                await db.execute("ALTER TABLE listings ADD COLUMN preview_checked_at TEXT")
            if "link_checked_at" not in listing_columns:
                await db.execute("ALTER TABLE listings ADD COLUMN link_checked_at TEXT")
            if "link_health" not in listing_columns:
                await db.execute(
                    "ALTER TABLE listings ADD COLUMN link_health TEXT NOT NULL DEFAULT 'unknown'"
                )
            if "link_failure_count" not in listing_columns:
                await db.execute(
                    "ALTER TABLE listings ADD COLUMN link_failure_count INTEGER NOT NULL DEFAULT 0"
                )
            if "link_health_notified_at" not in listing_columns:
                await db.execute(
                    "ALTER TABLE listings ADD COLUMN link_health_notified_at TEXT"
                )
            if "link_broken_since" not in listing_columns:
                await db.execute(
                    "ALTER TABLE listings ADD COLUMN link_broken_since TEXT"
                )
                await db.execute(
                    """
                    UPDATE listings
                    SET link_broken_since = ?
                    WHERE link_health = 'broken'
                    """,
                    (now_iso(),),
                )
            report_columns = {
                row["name"]
                for row in await (await db.execute("PRAGMA table_info(listing_reports)")).fetchall()
            }
            if "telegram_notified_at" not in report_columns:
                await db.execute("ALTER TABLE listing_reports ADD COLUMN telegram_notified_at TEXT")
            await db.commit()
        await self.cleanup_audit_events()

    async def cleanup_audit_events(self) -> None:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=AUDIT_RETENTION_DAYS)).isoformat()
        async with self.connect() as db:
            await db.execute("DELETE FROM audit_events WHERE created_at < ?", (cutoff,))
            await db.execute(
                """
                DELETE FROM audit_events
                WHERE id NOT IN (
                    SELECT id FROM audit_events ORDER BY id DESC LIMIT ?
                )
                """,
                (MAX_AUDIT_ROWS,),
            )
            await db.execute(
                "DELETE FROM listing_reports WHERE status='resolved' AND resolved_at < ?",
                (cutoff,),
            )
            await db.commit()

    async def _trim_audit_events(self, db: aiosqlite.Connection) -> None:
        cutoff = (
            datetime.now(timezone.utc) - timedelta(days=AUDIT_RETENTION_DAYS)
        ).isoformat()
        await db.execute("DELETE FROM audit_events WHERE created_at < ?", (cutoff,))
        await db.execute(
            """
            DELETE FROM audit_events
            WHERE id NOT IN (
                SELECT id FROM audit_events ORDER BY id DESC LIMIT ?
            )
            """,
            (MAX_AUDIT_ROWS,),
        )

    async def _ensure_capacity(self, incoming_bytes: int = 0) -> None:
        current = self.storage_bytes()
        if current + incoming_bytes > self.max_bytes - SQLITE_RESERVE_BYTES:
            raise StorageLimitError("The directory is at its configured storage limit.")

    async def create_listing(self, item: dict[str, Any]) -> None:
        async with self._write_lock:
            await self._ensure_capacity(len(json.dumps(item, ensure_ascii=False).encode("utf-8")) * 4 + 4096)
            checks = dict(DEFAULT_CHECKS)
            checks["platform_link_format"] = True
            async with self.connect() as db:
                try:
                    await db.execute("BEGIN IMMEDIATE")
                    await db.execute(
                        """
                        INSERT INTO listings (
                            id, platform, kind, category, language, url, host,
                            title, description, is_adult, checks_json, submitted_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            item["id"],
                            item["platform"],
                            item["kind"],
                            item["category"],
                            item["language"],
                            item["url"],
                            item["host"],
                            item["title"],
                            item["description"],
                            int(item["is_adult"]),
                            json.dumps(checks),
                            now_iso(),
                        ),
                    )
                    await db.execute(
                        """
                        INSERT INTO audit_events (listing_id, action, details_json, created_at)
                        VALUES (?, ?, ?, ?)
                        """,
                        (item["id"], "submitted", "{}", now_iso()),
                    )
                    await self._trim_audit_events(db)
                    await db.commit()
                except Exception:
                    await db.rollback()
                    raise

    async def list_listings(
        self,
        *,
        status: str,
        adult_allowed: bool,
        category: str | None = None,
        platform: str | None = None,
        language: str | None = None,
        query: str | None = None,
        submitted_after: str | None = None,
        sort: str = "popular",
        limit: int = 24,
        offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        conditions = ["status = ?"]
        parameters: list[Any] = [status]
        if status == "approved":
            conditions.append("link_health != 'broken'")
        if not adult_allowed:
            conditions.append("is_adult = 0")
        if category:
            conditions.append("category = ?")
            parameters.append(category)
        if platform:
            conditions.append("platform = ?")
            parameters.append(platform)
        if language:
            conditions.append("language = ?")
            parameters.append(language)
        if submitted_after:
            conditions.append("submitted_at >= ?")
            parameters.append(submitted_after)
        if query:
            conditions.append("(lower(title) LIKE ? ESCAPE '\\' OR lower(description) LIKE ? ESCAPE '\\')")
            escaped = query.lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            parameters.extend((f"%{escaped}%", f"%{escaped}%"))
        where = " AND ".join(conditions)
        order = (
            "is_verified DESC, score DESC, submitted_at DESC"
            if sort == "curated"
            else (
                "invite_opens_7d DESC, is_verified DESC, score DESC, submitted_at DESC"
                if sort == "popular"
                else "submitted_at DESC"
            )
        )
        async with self.connect() as db:
            total_row = await (await db.execute(
                f"SELECT COUNT(*) AS total FROM listings WHERE {where}",
                parameters,
            )).fetchone()
            rows = await (await db.execute(
                f"""
                SELECT listings.*,
                    COALESCE((
                        SELECT SUM(open_count)
                        FROM listing_invite_opens
                        WHERE listing_id = listings.id
                          AND opened_on >= date('now', '-6 days')
                    ), 0) AS invite_opens_7d
                FROM listings WHERE {where}
                ORDER BY {order}
                LIMIT ? OFFSET ?
                """,
                (*parameters, limit, offset),
            )).fetchall()
        return [self._row_to_dict(row) for row in rows], int(total_row["total"])

    async def list_languages(self, *, adult_allowed: bool) -> list[str]:
        async with self.connect() as db:
            rows = await (await db.execute(
                """
                SELECT DISTINCT language FROM listings
                WHERE status = 'approved' AND link_health != 'broken'
                  AND (? OR is_adult = 0)
                ORDER BY language
                """,
                (int(adult_allowed),),
            )).fetchall()
        return [row["language"] for row in rows]

    async def get_listing(self, listing_id: str) -> dict[str, Any] | None:
        async with self.connect() as db:
            row = await (await db.execute(
                """
                SELECT listings.*,
                    COALESCE((
                        SELECT SUM(open_count)
                        FROM listing_invite_opens
                        WHERE listing_id = listings.id
                          AND opened_on >= date('now', '-6 days')
                    ), 0) AS invite_opens_7d
                FROM listings WHERE id = ?
                """,
                (listing_id,),
            )).fetchone()
        return self._row_to_dict(row) if row else None

    async def record_invite_open(
        self,
        listing_id: str,
        *,
        adult_allowed: bool,
    ) -> int | None:
        opened_on = datetime.now(timezone.utc).date().isoformat()
        async with self._write_lock:
            async with self.connect() as db:
                try:
                    await db.execute("BEGIN IMMEDIATE")
                    listing = await (await db.execute(
                        """
                        SELECT id FROM listings
                        WHERE id = ? AND status = 'approved'
                          AND link_health != 'broken'
                          AND (? OR is_adult = 0)
                        """,
                        (listing_id, int(adult_allowed)),
                    )).fetchone()
                    if listing is None:
                        await db.rollback()
                        return None
                    await db.execute(
                        "DELETE FROM listing_invite_opens WHERE opened_on < date(?, '-6 days')",
                        (opened_on,),
                    )
                    await db.execute(
                        """
                        INSERT INTO listing_invite_opens (listing_id, opened_on, open_count)
                        VALUES (?, ?, 1)
                        ON CONFLICT(listing_id, opened_on)
                        DO UPDATE SET open_count = open_count + 1
                        """,
                        (listing_id, opened_on),
                    )
                    row = await (await db.execute(
                        """
                        SELECT COALESCE(SUM(open_count), 0) AS total
                        FROM listing_invite_opens
                        WHERE listing_id = ? AND opened_on >= date(?, '-6 days')
                        """,
                        (listing_id, opened_on),
                    )).fetchone()
                    await db.commit()
                    return int(row["total"])
                except Exception:
                    await db.rollback()
                    raise

    async def link_check_candidates(
        self,
        *,
        checked_before: str,
        limit: int = 5,
    ) -> list[dict[str, Any]]:
        async with self.connect() as db:
            rows = await (await db.execute(
                """
                SELECT * FROM listings
                WHERE status = 'approved'
                  AND (link_checked_at IS NULL OR link_checked_at < ?)
                ORDER BY COALESCE(link_checked_at, reviewed_at, submitted_at) ASC
                LIMIT ?
                """,
                (checked_before, limit),
            )).fetchall()
        return [self._row_to_dict(row) for row in rows]

    async def record_link_health_check(
        self,
        listing_id: str,
        result: dict[str, Any],
        *,
        checked_at: str,
    ) -> dict[str, Any] | None:
        confirmed_dead = (
            result.get("result") == "http_error"
            and result.get("status_code") in {404, 410}
        )
        reachable = result.get("reachable") is True
        async with self._write_lock:
            async with self.connect() as db:
                try:
                    await db.execute("BEGIN IMMEDIATE")
                    row = await (await db.execute(
                        """
                        SELECT link_health, link_failure_count,
                            link_health_notified_at, link_broken_since
                        FROM listings WHERE id = ? AND status = 'approved'
                        """,
                        (listing_id,),
                    )).fetchone()
                    if row is None:
                        await db.rollback()
                        return None

                    old_health = row["link_health"]
                    failures = int(row["link_failure_count"])
                    broken_since = row["link_broken_since"]
                    if reachable:
                        health = "healthy"
                        failures = 0
                    elif confirmed_dead:
                        failures += 1
                        health = "broken" if failures >= 2 else old_health
                    else:
                        failures = 0
                        health = old_health

                    notified_at = row["link_health_notified_at"]
                    if health != "broken" or old_health != "broken":
                        notified_at = None
                    if health != "broken":
                        broken_since = None
                    elif old_health != "broken" or broken_since is None:
                        broken_since = checked_at
                    await db.execute(
                        """
                        UPDATE listings
                        SET link_checked_at = ?, link_health = ?,
                            link_failure_count = ?, link_health_notified_at = ?,
                            link_broken_since = ?
                        WHERE id = ?
                        """,
                        (
                            checked_at,
                            health,
                            failures,
                            notified_at,
                            broken_since,
                            listing_id,
                        ),
                    )
                    await db.commit()
                except Exception:
                    await db.rollback()
                    raise
        return await self.get_listing(listing_id)

    async def delete_stale_broken_listings(
        self,
        *,
        broken_before: str,
        confirmed_after: str,
    ) -> int:
        async with self._write_lock:
            async with self.connect() as db:
                try:
                    await db.execute("BEGIN IMMEDIATE")
                    rows = await (await db.execute(
                        """
                        SELECT id FROM listings
                        WHERE status = 'approved'
                          AND link_health = 'broken'
                          AND link_broken_since IS NOT NULL
                          AND link_broken_since <= ?
                          AND link_failure_count >= 2
                          AND link_checked_at >= ?
                        """,
                        (broken_before, confirmed_after),
                    )).fetchall()
                    listing_ids = [row["id"] for row in rows]
                    for table in (
                        "listing_reports",
                        "audit_events",
                        "listing_invite_opens",
                    ):
                        await db.executemany(
                            f"DELETE FROM {table} WHERE listing_id = ?",
                            ((listing_id,) for listing_id in listing_ids),
                        )
                    await db.executemany(
                        "DELETE FROM listings WHERE id = ?",
                        ((listing_id,) for listing_id in listing_ids),
                    )
                    await db.commit()
                except Exception:
                    await db.rollback()
                    raise
        return len(listing_ids)

    async def pending_link_health_notifications(
        self,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        async with self.connect() as db:
            rows = await (await db.execute(
                """
                SELECT * FROM listings
                WHERE status = 'approved' AND link_health = 'broken'
                  AND link_health_notified_at IS NULL
                ORDER BY link_checked_at ASC
                LIMIT ?
                """,
                (limit,),
            )).fetchall()
        return [self._row_to_dict(row) for row in rows]

    async def mark_link_health_notified(self, listing_id: str) -> None:
        async with self.connect() as db:
            await db.execute(
                """
                UPDATE listings SET link_health_notified_at = ?
                WHERE id = ? AND link_health = 'broken'
                """,
                (now_iso(), listing_id),
            )
            await db.commit()

    async def preview_candidates(
        self,
        *,
        checked_before: str,
        limit: int = 5,
    ) -> list[dict[str, Any]]:
        async with self.connect() as db:
            rows = await (await db.execute(
                """
                SELECT * FROM listings
                WHERE status='approved'
                  AND (preview_checked_at IS NULL OR preview_checked_at < ?)
                ORDER BY COALESCE(preview_checked_at, reviewed_at, submitted_at) ASC
                LIMIT ?
                """,
                (checked_before, limit),
            )).fetchall()
        return [self._row_to_dict(row) for row in rows]

    async def set_listing_preview(
        self,
        listing_id: str,
        *,
        image_url: str | None,
        checked_at: str,
    ) -> None:
        if image_url is not None and len(image_url) > 2_048:
            raise ValueError("Preview image URL is too long.")
        async with self._write_lock:
            async with self.connect() as db:
                await db.execute(
                    """
                    UPDATE listings
                    SET preview_image_url = ?, preview_checked_at = ?
                    WHERE id = ? AND status = 'approved'
                    """,
                    (image_url, checked_at, listing_id),
                )
                await db.commit()

    async def pending_listing_notifications(self, limit: int = 20) -> list[dict[str, Any]]:
        async with self.connect() as db:
            rows = await (await db.execute(
                """
                SELECT * FROM listings
                WHERE status='pending' AND telegram_notified_at IS NULL
                ORDER BY submitted_at ASC LIMIT ?
                """,
                (limit,),
            )).fetchall()
        return [self._row_to_dict(row) for row in rows]

    async def mark_listing_notified(self, listing_id: str) -> None:
        async with self.connect() as db:
            await db.execute(
                "UPDATE listings SET telegram_notified_at=? WHERE id=?",
                (now_iso(), listing_id),
            )
            await db.commit()

    async def pending_report_notifications(self, limit: int = 20) -> list[dict[str, Any]]:
        async with self.connect() as db:
            rows = await (await db.execute(
                """
                SELECT * FROM listing_reports
                WHERE status='open' AND telegram_notified_at IS NULL
                ORDER BY created_at ASC LIMIT ?
                """,
                (limit,),
            )).fetchall()
        return [dict(row) for row in rows]

    async def mark_report_notified(self, report_id: str) -> None:
        async with self.connect() as db:
            await db.execute(
                "UPDATE listing_reports SET telegram_notified_at=? WHERE id=?",
                (now_iso(), report_id),
            )
            await db.commit()

    async def review_listing(
        self,
        listing_id: str,
        *,
        action: str,
        score: int | None,
        score_note: str,
        is_verified: bool,
        checks: dict[str, bool],
        adult: bool,
        category: str,
    ) -> dict[str, Any]:
        if action not in {"approve", "reject"}:
            raise ValueError("Choose approve or reject.")
        async with self._write_lock:
            async with self.connect() as db:
                try:
                    await db.execute("BEGIN IMMEDIATE")
                    current = await (await db.execute(
                        "SELECT id FROM listings WHERE id = ?",
                        (listing_id,),
                    )).fetchone()
                    if not current:
                        raise ListingNotFoundError(listing_id)
                    reviewed_at = now_iso()
                    await db.execute(
                        """
                        UPDATE listings
                        SET status = ?, score = ?, score_note = ?, is_verified = ?,
                            checks_json = ?, is_adult = ?, category = ?, reviewed_at = ?
                        WHERE id = ?
                        """,
                        (
                            "approved" if action == "approve" else "rejected",
                            score,
                            score_note,
                            int(is_verified),
                            json.dumps(checks),
                            int(adult),
                            category,
                            reviewed_at,
                            listing_id,
                        ),
                    )
                    await db.execute(
                        """
                        INSERT INTO audit_events (listing_id, action, details_json, created_at)
                        VALUES (?, ?, ?, ?)
                        """,
                        (
                            listing_id,
                            action,
                            json.dumps(
                                {
                                    "score": score,
                                    "is_verified": is_verified,
                                    "adult": adult,
                                },
                            ),
                            reviewed_at,
                        ),
                    )
                    await self._trim_audit_events(db)
                    await db.commit()
                except Exception:
                    await db.rollback()
                    raise
        result = await self.get_listing(listing_id)
        if result is None:
            raise ListingNotFoundError(listing_id)
        return result

    async def set_reachability(
        self,
        listing_id: str,
        result: dict[str, Any],
    ) -> dict[str, Any]:
        async with self._write_lock:
            async with self.connect() as db:
                try:
                    await db.execute("BEGIN IMMEDIATE")
                    row = await (await db.execute(
                        "SELECT checks_json FROM listings WHERE id = ?",
                        (listing_id,),
                    )).fetchone()
                    if not row:
                        raise ListingNotFoundError(listing_id)
                    checks = json.loads(row["checks_json"])
                    checks["link_reachable"] = bool(result.get("reachable"))
                    checks["reachability_result"] = result
                    await db.execute(
                        "UPDATE listings SET checks_json = ? WHERE id = ?",
                        (json.dumps(checks), listing_id),
                    )
                    await db.execute(
                        """
                        INSERT INTO audit_events (listing_id, action, details_json, created_at)
                        VALUES (?, ?, ?, ?)
                        """,
                        (listing_id, "reachability_checked", json.dumps(result), now_iso()),
                    )
                    await self._trim_audit_events(db)
                    await db.commit()
                except Exception:
                    await db.rollback()
                    raise
        result_listing = await self.get_listing(listing_id)
        if result_listing is None:
            raise ListingNotFoundError(listing_id)
        return result_listing

    async def telegram_decide(self, listing_id: str, action: str) -> dict[str, Any]:
        listing = await self.get_listing(listing_id)
        if listing is None:
            raise ListingNotFoundError(listing_id)
        next_status = "approved" if action == "approve" else "rejected"
        if listing["status"] == next_status:
            return listing
        checks = dict(listing["checks"])
        checks["platform_link_format"] = True
        return await self.review_listing(
            listing_id,
            action=action,
            score=listing["score"],
            score_note=listing["score_note"],
            is_verified=listing["is_verified"] and all(checks.values()),
            checks=checks,
            adult=listing["is_adult"],
            category=listing["category"],
        )

    async def update_telegram_progress(
        self,
        listing_id: str,
        *,
        action: str,
        check_key: str | None = None,
        check_value: bool | None = None,
        category: str | None = None,
        score: int | None = None,
        set_score: bool = False,
        score_note: str | None = None,
        set_score_note: bool = False,
        is_adult: bool | None = None,
        is_verified: bool | None = None,
    ) -> dict[str, Any]:
        async with self._write_lock:
            async with self.connect() as db:
                try:
                    await db.execute("BEGIN IMMEDIATE")
                    row = await (await db.execute(
                        "SELECT * FROM listings WHERE id = ?",
                        (listing_id,),
                    )).fetchone()
                    if not row:
                        raise ListingNotFoundError(listing_id)
                    listing = self._row_to_dict(row)
                    checks = listing["checks"]
                    if check_key is not None and check_key in DEFAULT_CHECKS:
                        checks[check_key] = bool(check_value)
                    next_score = score if set_score else listing["score"]
                    next_score_note = (
                        score_note if set_score_note else listing["score_note"]
                    )
                    next_adult = listing["is_adult"] if is_adult is None else is_adult
                    next_category = category or listing["category"]
                    if category is not None and category != listing["category"]:
                        checks["category_correct"] = False
                    if is_adult is not None and is_adult != listing["is_adult"]:
                        checks["adult_label_correct"] = False
                    if next_adult and category is None:
                        next_category = "adult"
                    elif (
                        is_adult is False
                        and category is None
                        and next_category == "adult"
                    ):
                        next_category = "other"
                    if next_category == "adult":
                        next_adult = True
                    next_verified = (
                        listing["is_verified"] if is_verified is None else is_verified
                    )
                    if not all(checks.values()):
                        next_verified = False
                    if next_verified and not all(checks.values()):
                        raise ValueError("Complete all review checks before marking verified.")
                    if next_verified and listing["status"] == "pending":
                        next_verified = False
                    await db.execute(
                        """
                        UPDATE listings
                        SET checks_json = ?, score = ?, score_note = ?, is_adult = ?,
                            category = ?, is_verified = ?
                        WHERE id = ?
                        """,
                        (
                            json.dumps(checks),
                            next_score,
                            next_score_note,
                            int(next_adult),
                            next_category,
                            int(next_verified),
                            listing_id,
                        ),
                    )
                    details = {
                        "check_key": check_key,
                        "check_value": check_value,
                        "score": next_score,
                        "is_adult": next_adult,
                        "is_verified": next_verified,
                    }
                    await db.execute(
                        """
                        INSERT INTO audit_events (listing_id, action, details_json, created_at)
                        VALUES (?, ?, ?, ?)
                        """,
                        (listing_id, action, json.dumps(details), now_iso()),
                    )
                    await self._trim_audit_events(db)
                    await db.commit()
                except Exception:
                    await db.rollback()
                    raise
        result = await self.get_listing(listing_id)
        if result is None:
            raise ListingNotFoundError(listing_id)
        return result

    async def create_report(
        self,
        *,
        report_id: str,
        listing_id: str,
        reason: str,
        details: str,
    ) -> dict[str, Any]:
        async with self._write_lock:
            await self._ensure_capacity(len(details.encode("utf-8")) * 2 + 1024)
            async with self.connect() as db:
                open_count = await (await db.execute(
                    "SELECT COUNT(*) AS total FROM listing_reports WHERE status='open'"
                )).fetchone()
                if int(open_count["total"]) >= MAX_OPEN_REPORTS:
                    raise StorageLimitError("The report queue is full. Please try again later.")
                await db.execute(
                    """
                    INSERT INTO listing_reports
                    (id, listing_id, reason, details, created_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (report_id, listing_id, reason, details, now_iso()),
                )
                await db.commit()
                row = await (await db.execute(
                    "SELECT * FROM listing_reports WHERE id = ?",
                    (report_id,),
                )).fetchone()
        return dict(row)

    async def get_report(self, report_id: str) -> dict[str, Any] | None:
        async with self.connect() as db:
            row = await (await db.execute(
                "SELECT * FROM listing_reports WHERE id = ?",
                (report_id,),
            )).fetchone()
        return dict(row) if row else None

    async def resolve_report(self, report_id: str, *, remove_listing: bool) -> dict[str, Any]:
        async with self._write_lock:
            async with self.connect() as db:
                try:
                    await db.execute("BEGIN IMMEDIATE")
                    row = await (await db.execute(
                        "SELECT * FROM listing_reports WHERE id = ?",
                        (report_id,),
                    )).fetchone()
                    if not row:
                        raise ReportNotFoundError(report_id)
                    if row["status"] != "open":
                        raise ValueError("This report has already been resolved.")
                    now = now_iso()
                    await db.execute(
                        "UPDATE listing_reports SET status='resolved', resolved_at=? WHERE id=?",
                        (now, report_id),
                    )
                    if remove_listing:
                        await db.execute(
                            """
                            UPDATE listings SET status='rejected', is_verified=0,
                                reviewed_at=? WHERE id=?
                            """,
                            (now, row["listing_id"]),
                        )
                    await db.execute(
                        """
                        INSERT INTO audit_events (listing_id, action, details_json, created_at)
                        VALUES (?, ?, ?, ?)
                        """,
                        (
                            row["listing_id"],
                            "report_resolved",
                            json.dumps({"report_id": report_id, "removed": remove_listing}),
                            now,
                        ),
                    )
                    await self._trim_audit_events(db)
                    await db.commit()
                except Exception:
                    await db.rollback()
                    raise
        result = await self.get_report(report_id)
        if result is None:
            raise ReportNotFoundError(report_id)
        return result

    @staticmethod
    def _row_to_dict(row: aiosqlite.Row) -> dict[str, Any]:
        result = dict(row)
        result["is_adult"] = bool(result["is_adult"])
        result["is_verified"] = bool(result["is_verified"])
        result["checks"] = json.loads(result.pop("checks_json"))
        return result


database = Database()
