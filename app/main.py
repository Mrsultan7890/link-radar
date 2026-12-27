import asyncio
import html
import logging
import re
import sqlite3
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit, urlunsplit

from starlette.types import ASGIApp, Message, Receive, Scope, Send
from fastapi import (
    FastAPI,
    HTTPException,
    Query,
    Request,
    Response,
)
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator

from app.auth import (
    ADULT_COOKIE,
    ADULT_TTL_SECONDS,
    create_signed_value,
    has_adult_access,
)
from app.catalog import (
    CATEGORIES,
    DEFAULT_CHECKS,
    KINDS,
    PLATFORMS,
    VERIFICATION_LABELS,
)
from app.config import settings
from app.database import StorageLimitError, database
from app.links import LinkValidationError, validate_platform_url
from app.link_health import link_health_worker
from app.previews import is_allowed_preview_image_url, preview_worker
from app.telegram import notification_worker, run_review_bot

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)
STATIC_DIR = Path(__file__).parent / "static"
GOOGLE_VERIFICATION_FILE = (
    Path(__file__).resolve().parent.parent / "googlec2c76dcefaf4640e.html"
)
YANDEX_VERIFICATION_FILE = (
    Path(__file__).resolve().parent.parent / "yandex_673054a44074aca1.html"
)
GUIDE_DIR = STATIC_DIR / "guides"
GUIDE_SLUGS = (
    "find-chat-groups",
    "find-telegram-groups",
    "find-whatsapp-groups",
    "find-discord-servers",
    "find-signal-groups",
    "find-online-study-groups",
    "find-language-exchange-groups",
    "find-gaming-communities",
    "find-local-community-groups",
    "find-18-plus-channels-safely",
    "adult-video-links-safety",
)
LANGUAGE_PATTERN = re.compile(r"^[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})?$")
EMAIL_PATTERN = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,190}\.[^@\s]{2,24}$")
_submission_windows: dict[str, list[float]] = {}
_rate_lock = asyncio.Lock()


class SubmissionPayload(BaseModel):
    platform: str
    kind: str
    category: str
    language: str = Field(min_length=2, max_length=16)
    url: str = Field(min_length=8, max_length=2_000)
    title: str = Field(min_length=2, max_length=72)
    description: str = Field(min_length=8, max_length=280)
    is_adult: bool = False

    @field_validator("title", "description", "language", mode="before")
    @classmethod
    def trim_text(cls, value: Any) -> Any:
        return value.strip() if isinstance(value, str) else value


class AdultConfirmation(BaseModel):
    confirmed: bool


class ReportPayload(BaseModel):
    listing_id: str = Field(min_length=36, max_length=36)
    reason: str
    details: str = Field(default="", max_length=240)

    @field_validator("details", mode="before")
    @classmethod
    def trim_details(cls, value: Any) -> Any:
        return value.strip() if isinstance(value, str) else value

    @field_validator("listing_id", mode="before")
    @classmethod
    def trim_listing_id(cls, value: Any) -> Any:
        return value.strip() if isinstance(value, str) else value


@asynccontextmanager
async def lifespan(app: FastAPI):
    await database.initialize()
    bot_task = asyncio.create_task(run_review_bot()) if settings.telegram_review_enabled else None
    outbox_task = (
        asyncio.create_task(notification_worker())
        if settings.telegram_review_enabled
        else None
    )
    previews_task = (
        asyncio.create_task(preview_worker())
        if settings.telegram_review_enabled
        else None
    )
    link_health_task = (
        asyncio.create_task(link_health_worker())
        if settings.telegram_review_enabled
        else None
    )
    if not settings.telegram_review_enabled:
        logger.warning("Telegram moderation is not configured; production requires it.")
    try:
        yield
    finally:
        for task in (bot_task, outbox_task, previews_task, link_health_task):
            if task is not None:
                task.cancel()
        for task in (bot_task, outbox_task, previews_task, link_health_task):
            if task is not None:
                try:
                    await task
                except asyncio.CancelledError:
                    pass


app = FastAPI(
    title=settings.app_name,
    version="1.0.0",
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


class RequestSizeLimitMiddleware:
    def __init__(self, app: ASGIApp, max_bytes: int):
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = dict(scope.get("headers", []))
        content_length = headers.get(b"content-length")
        if content_length:
            try:
                if int(content_length) > self.max_bytes:
                    await JSONResponse(
                        status_code=413,
                        content={"detail": "Request body is too large."},
                    )(scope, receive, send)
                    return
            except ValueError:
                await JSONResponse(
                    status_code=400,
                    content={"detail": "Invalid content length."},
                )(scope, receive, send)
                return
        body = bytearray()
        disconnected = False
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                disconnected = True
                break
            if message["type"] != "http.request":
                continue
            body.extend(message.get("body", b""))
            if len(body) > self.max_bytes:
                await JSONResponse(
                    status_code=413,
                    content={"detail": "Request body is too large."},
                )(scope, receive, send)
                return
            if not message.get("more_body", False):
                break
        if disconnected:
            return
        replayed = False

        async def replay_receive() -> Message:
            nonlocal replayed
            if not replayed:
                replayed = True
                return {
                    "type": "http.request",
                    "body": bytes(body),
                    "more_body": False,
                }
            return await receive()

        await self.app(scope, replay_receive, send)


app.add_middleware(
    RequestSizeLimitMiddleware,
    max_bytes=settings.request_body_max_bytes,
)


@app.middleware("http")
async def security_response_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    if settings.env.lower() == "production":
        response.headers.setdefault(
            "Strict-Transport-Security",
            "max-age=31536000; includeSubDomains",
        )
    return response


async def _rate_limit_submission(request: Request) -> None:
    now = time.monotonic()
    client_host = request.client.host if request.client else "unknown"
    async with _rate_lock:
        window = [
            timestamp
            for timestamp in _submission_windows.get(client_host, [])
            if now - timestamp < 3600
        ]
        if len(window) >= 5:
            _submission_windows[client_host] = window
            raise HTTPException(
                status_code=429,
                detail="You have reached the submission limit. Please try later.",
            )
        window.append(now)
        _submission_windows[client_host] = window
        if len(_submission_windows) > 2_000:
            for host, timestamps in list(_submission_windows.items()):
                if not timestamps or now - timestamps[-1] >= 3600:
                    del _submission_windows[host]


def _public_listing(item: dict[str, Any]) -> dict[str, Any]:
    checks = item["checks"]
    preview_image_url = item.get("preview_image_url")
    if not is_allowed_preview_image_url(item["platform"], preview_image_url):
        preview_image_url = None
    return {
        "id": item["id"],
        "platform": item["platform"],
        "kind": item["kind"],
        "category": item["category"],
        "language": item["language"],
        "url": item["url"],
        "title": item["title"],
        "description": item["description"],
        "is_adult": item["is_adult"],
        "is_verified": item["is_verified"],
        "score": item["score"],
        "score_note": item["score_note"],
        "invite_opens_7d": item["invite_opens_7d"],
        "link_health": item["link_health"],
        "link_checked_at": item["link_checked_at"],
        "preview_image_url": preview_image_url,
        "verification_steps": [
            VERIFICATION_LABELS[key]
            for key, passed in checks.items()
            if passed and key in VERIFICATION_LABELS
        ],
        "submitted_at": item["submitted_at"],
    }


def _secure_cookie() -> bool:
    return settings.env.lower() == "production"


@app.get("/")
async def home():
    return _html_page(STATIC_DIR / "index.html", "/")


@app.get("/googlec2c76dcefaf4640e.html", include_in_schema=False)
async def google_site_verification():
    return FileResponse(GOOGLE_VERIFICATION_FILE, media_type="text/html")


@app.get("/yandex_673054a44074aca1.html", include_in_schema=False)
async def yandex_site_verification():
    return FileResponse(YANDEX_VERIFICATION_FILE, media_type="text/html")


def _canonical_url(path: str) -> str:
    base = urlsplit(settings.public_base_url)
    origin = urlunsplit((base.scheme, base.netloc, "", "", "")).rstrip("/")
    return f"{origin}{path}"


def _html_page(path: Path, canonical_path: str) -> Response:
    content = path.read_text(encoding="utf-8").replace(
        "{{CANONICAL_URL}}",
        html.escape(_canonical_url(canonical_path), quote=True),
    )
    return Response(content, media_type="text/html; charset=utf-8")


@app.get("/about")
async def about_page():
    return _html_page(STATIC_DIR / "about.html", "/about")


@app.get("/privacy")
async def privacy_page():
    return _html_page(STATIC_DIR / "privacy.html", "/privacy")


@app.get("/terms")
async def terms_page():
    return _html_page(STATIC_DIR / "terms.html", "/terms")


@app.get("/guidelines")
async def guidelines_page():
    return _html_page(STATIC_DIR / "guidelines.html", "/guidelines")


@app.get("/guides/{slug}")
async def seo_guide(slug: str):
    if slug not in GUIDE_SLUGS:
        raise HTTPException(status_code=404, detail="Page not found.")
    return _html_page(GUIDE_DIR / f"{slug}.html", f"/guides/{slug}")


@app.get("/sitemap.xml", include_in_schema=False)
async def sitemap():
    paths = (
        "/",
        "/about",
        "/privacy",
        "/terms",
        "/guidelines",
        *(f"/guides/{slug}" for slug in GUIDE_SLUGS),
    )
    entries = "".join(
        f"<url><loc>{html.escape(_canonical_url(path))}</loc></url>"
        for path in paths
    )
    return Response(
        f'<?xml version="1.0" encoding="UTF-8"?>'
        f'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{entries}</urlset>',
        media_type="application/xml",
    )


@app.get("/robots.txt", include_in_schema=False)
async def robots():
    return Response(
        f"User-agent: *\nAllow: /\nDisallow: /api/\n"
        f"Sitemap: {_canonical_url('/sitemap.xml')}\n",
        media_type="text/plain",
    )


@app.get("/healthz")
async def health():
    return {"status": "ok"}


@app.get("/api/meta")
async def metadata():
    return {
        "platforms": PLATFORMS,
        "kinds": KINDS,
        "categories": CATEGORIES,
        "verification_labels": VERIFICATION_LABELS,
        "submission_review_hours": 24,
        "contact_email": settings.public_contact_email
        if EMAIL_PATTERN.fullmatch(settings.public_contact_email)
        else "",
        "ads": {
            "enabled": settings.ads_enabled,
            "client_id": settings.adsense_client_id,
            "directory_slot": settings.adsense_slot_directory,
        },
    }


@app.get("/api/languages")
async def available_languages(request: Request):
    return {
        "languages": await database.list_languages(
            adult_allowed=has_adult_access(request),
        )
    }


@app.post("/api/adult/confirm")
async def confirm_adult(payload: AdultConfirmation, response: Response):
    if not payload.confirmed:
        response.delete_cookie(ADULT_COOKIE, path="/")
        return {"adult_access": False}
    response.set_cookie(
        ADULT_COOKIE,
        create_signed_value("adult", ADULT_TTL_SECONDS),
        max_age=ADULT_TTL_SECONDS,
        httponly=True,
        secure=_secure_cookie(),
        samesite="strict",
        path="/",
    )
    return {"adult_access": True}


@app.get("/api/listings")
async def public_listings(
    request: Request,
    category: str | None = Query(default=None, max_length=32),
    platform: str | None = Query(default=None, max_length=16),
    language: str | None = Query(default=None, max_length=16),
    q: str | None = Query(default=None, max_length=80),
    sort: Literal["curated", "newest", "popular"] = "curated",
    limit: int = Query(default=24, ge=1, le=48),
    offset: int = Query(default=0, ge=0, le=100_000),
):
    if category and category not in CATEGORIES:
        raise HTTPException(status_code=422, detail="Choose a listed category.")
    if platform and platform not in PLATFORMS:
        raise HTTPException(status_code=422, detail="Choose a supported platform.")
    if language and not LANGUAGE_PATTERN.fullmatch(language):
        raise HTTPException(status_code=422, detail="Enter a valid language code.")
    listings, total = await database.list_listings(
        status="approved",
        adult_allowed=has_adult_access(request),
        category=category,
        platform=platform,
        language=language,
        query=q.strip() if q else None,
        sort=sort,
        limit=limit,
        offset=offset,
    )
    return {
        "items": [_public_listing(item) for item in listings],
        "total": total,
        "limit": limit,
        "offset": offset,
        "adult_access": has_adult_access(request),
    }


@app.get("/api/listings/{listing_id}")
async def public_listing(listing_id: str, request: Request):
    item = await database.get_listing(listing_id)
    if not item or item["status"] != "approved":
        raise HTTPException(status_code=404, detail="Listing not found.")
    if item["is_adult"] and not has_adult_access(request):
        raise HTTPException(status_code=404, detail="Listing not found.")
    return _public_listing(item)


@app.post("/api/listings/{listing_id}/invite-open")
async def record_invite_open(listing_id: str, request: Request):
    invite_opens_7d = await database.record_invite_open(
        listing_id,
        adult_allowed=has_adult_access(request),
    )
    if invite_opens_7d is None:
        raise HTTPException(status_code=404, detail="Listing not found.")
    return {"invite_opens_7d": invite_opens_7d}


@app.post("/api/submissions", status_code=202)
async def create_submission(payload: SubmissionPayload, request: Request):
    await _rate_limit_submission(request)
    if payload.platform not in PLATFORMS:
        raise HTTPException(status_code=422, detail="Choose a supported platform.")
    if payload.kind not in KINDS:
        raise HTTPException(status_code=422, detail="Choose a listing type.")
    if payload.category not in CATEGORIES:
        raise HTTPException(status_code=422, detail="Choose a listed category.")
    if not LANGUAGE_PATTERN.fullmatch(payload.language):
        raise HTTPException(status_code=422, detail="Enter a language code like en or hi.")
    try:
        link = validate_platform_url(payload.platform, payload.url)
    except LinkValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    is_adult = payload.is_adult or payload.category == "adult"
    category = "adult" if is_adult else payload.category
    item = {
        "id": str(uuid.uuid4()),
        "platform": payload.platform,
        "kind": payload.kind,
        "category": category,
        "language": payload.language.lower(),
        "url": link.url,
        "host": link.host,
        "title": payload.title,
        "description": payload.description,
        "is_adult": is_adult,
    }
    try:
        await database.create_listing(item)
    except StorageLimitError as exc:
        raise HTTPException(status_code=507, detail=str(exc)) from exc
    except sqlite3.IntegrityError as exc:
        if getattr(exc, "sqlite_errorname", "") == "SQLITE_CONSTRAINT_UNIQUE":
            raise HTTPException(
                status_code=409,
                detail="This link has already been submitted.",
            ) from exc
        raise
    return {
        "id": item["id"],
        "status": "pending",
        "message": "Thanks. Your link is in review and should be checked within 24 hours.",
    }


@app.post("/api/reports", status_code=202)
async def create_report(payload: ReportPayload, request: Request):
    await _rate_limit_submission(request)
    allowed_reasons = {"broken", "wrong", "spam", "adult", "other"}
    if payload.reason not in allowed_reasons:
        raise HTTPException(status_code=422, detail="Choose a report reason.")
    listing = await database.get_listing(payload.listing_id)
    if (
        listing is None
        or listing["status"] != "approved"
        or (listing["is_adult"] and not has_adult_access(request))
    ):
        raise HTTPException(status_code=404, detail="Listing not found.")
    report = {
        "id": str(uuid.uuid4()),
        "listing_id": listing["id"],
        "reason": payload.reason,
        "details": payload.details,
    }
    try:
        await database.create_report(
            report_id=report["id"],
            listing_id=report["listing_id"],
            reason=report["reason"],
            details=report["details"],
        )
    except StorageLimitError as exc:
        raise HTTPException(status_code=507, detail=str(exc)) from exc
    return {
        "id": report["id"],
        "status": "open",
        "message": "Thanks for letting us know. A person will review this report.",
    }
