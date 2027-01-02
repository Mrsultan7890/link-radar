import asyncio
import html
import json
import logging
import random
import re
import sqlite3
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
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
from app.link_health import link_health_worker
from app.previews import is_allowed_preview_image_url, preview_worker
from app.submissions import LANGUAGE_PATTERN, build_listing_submission
from app.telegram import notification_worker, run_review_bot

logging.basicConfig(level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)
STATIC_DIR = Path(__file__).parent / "static"
ADSTERRA_NATIVE_AD_SRC = (
    "https://brijmohan.org/21/0f66fc106451b8830806ffdb553be719"
)
ADSTERRA_NATIVE_AD_CONTAINER = "container-0f66fc106451b8830806ffdb553be719"
ADSTERRA_SMARTLINK_URL = "https://asiaso.org/4/333c0ac1a5a451b354f8787da71e944a"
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
PLATFORM_PAGE_CONTENT = {
    "telegram": {
        "title": "Telegram Groups and Channels to Join | Gather",
        "description": "Find public Telegram groups and channels by topic and language. Browse reviewed community links and check each listing before joining.",
        "heading": "Find public Telegram groups and channels",
        "intro": "Explore public Telegram groups and channels by topic, language, and community type. Review a listing before opening its Telegram link.",
        "about_heading": "Explore Telegram groups and channels",
        "about": "Telegram groups are built for member conversations, while channels mainly share updates from admins. Public links often use t.me. Check the group description and rules so you know what is shared and whether members can post.",
        "guide_slug": "find-telegram-groups",
    },
    "whatsapp": {
        "title": "Public WhatsApp Groups to Join | Gather",
        "description": "Discover public WhatsApp group links by interest, language, and community type. Review each listing before opening its invite.",
        "heading": "Find public WhatsApp groups",
        "intro": "Browse public WhatsApp groups for shared interests, local communities, learning, and more. Listings include a description to help you decide whether an invite is relevant.",
        "about_heading": "Browse WhatsApp group invites",
        "about": "WhatsApp groups bring conversations into a shared chat. Invite links can be revoked or changed by group admins, so an old link may stop working. Check the group name and purpose before joining, and avoid sharing personal information with people you do not know.",
        "guide_slug": "find-whatsapp-groups",
    },
    "discord": {
        "title": "Discord Servers to Join | Gather",
        "description": "Find public Discord servers for gaming, learning, hobbies, and more. Browse reviewed listings and check each server before joining.",
        "heading": "Find public Discord servers",
        "intro": "Explore public Discord servers by topic and language, from gaming communities to study groups and creative projects. Read the listing before opening a server invite.",
        "about_heading": "Explore Discord servers by interest",
        "about": "Discord servers organize conversations into channels, often with separate spaces for announcements, questions, and voice chat. Server rules and moderation are set by their owners. Review those details and use Discord's safety controls if a community is not a good fit.",
        "guide_slug": "find-discord-servers",
    },
    "signal": {
        "title": "Public Signal Groups to Join | Gather",
        "description": "Browse public Signal group links by topic and language. Check each community description before opening its Signal invite.",
        "heading": "Find public Signal groups",
        "intro": "Discover public Signal groups for interests, communities, and conversation. Browse available listings and review the group information before opening an invite.",
        "about_heading": "Browse Signal group invites",
        "about": "Signal group invite links are managed by group members and may be disabled or reset. Check that a listing matches the group you intend to join. Signal conversations are end-to-end encrypted, but group membership and profile visibility still depend on your settings.",
        "guide_slug": "find-signal-groups",
    },
}
EMAIL_PATTERN = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,190}\.[^@\s]{2,24}$")
ListingPeriod = Literal["today", "week", "month"]
_submission_windows: dict[str, list[float]] = {}
_rate_lock = asyncio.Lock()


class SubmissionPayload(BaseModel):
    platform: str
    kind: str
    category: str
    language: str = Field(min_length=2, max_length=16)
    url: str = Field(min_length=8, max_length=2_000)
    title: str = Field(min_length=2, max_length=72)
    description: str = Field(default="", max_length=280)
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


@app.get("/telegram")
async def telegram_directory_page(
    request: Request,
    period: ListingPeriod | None = None,
):
    return await _platform_directory_page("telegram", request, period)


@app.get("/whatsapp")
async def whatsapp_directory_page(
    request: Request,
    period: ListingPeriod | None = None,
):
    return await _platform_directory_page("whatsapp", request, period)


@app.get("/discord")
async def discord_directory_page(
    request: Request,
    period: ListingPeriod | None = None,
):
    return await _platform_directory_page("discord", request, period)


@app.get("/signal")
async def signal_directory_page(
    request: Request,
    period: ListingPeriod | None = None,
):
    return await _platform_directory_page("signal", request, period)


@app.get("/listing/{listing_id}")
async def listing_detail_page(listing_id: str):
    if not re.fullmatch(r"[0-9a-fA-F-]{36}", listing_id):
        raise HTTPException(status_code=404, detail="Listing not found.")
    return _html_page(
        STATIC_DIR / "listing.html",
        f"/listing/{listing_id.lower()}",
    )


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


def _period_start(period: ListingPeriod | None) -> str | None:
    if period is None:
        return None
    now = datetime.now(timezone.utc)
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    if period == "week":
        start -= timedelta(days=start.weekday())
    elif period == "month":
        start = start.replace(day=1)
    return start.isoformat(timespec="seconds")


def _platform_period_filters(
    platform: str,
    active_period: ListingPeriod | None,
) -> str:
    options = (
        (None, "Popular"),
        ("today", "New today"),
        ("week", "This week"),
        ("month", "This month"),
    )
    links = []
    for period, label in options:
        href = f"/{platform}"
        if period:
            href += f"?period={period}"
        active = period == active_period
        class_name = "period-filter active" if active else "period-filter"
        current = ' aria-current="page"' if active else ""
        links.append(
            f'<a class="{class_name}" href="{href}"{current}>'
            f"{label}</a>"
        )
    return "".join(links)


def _sponsored_smartlink_markup() -> str:
    return (
        '<aside class="sponsor-offer" aria-label="Advertisement">'
        "<p>SPONSORED</p>"
        f'<a href="{ADSTERRA_SMARTLINK_URL}" target="_blank" '
        'rel="sponsored nofollow noopener noreferrer">'
        'View sponsored offer <span aria-hidden="true">↗</span></a>'
        "</aside>"
    )


def _html_page(
    path: Path,
    canonical_path: str,
    *,
    sponsored_smartlink: bool = False,
) -> Response:
    content = path.read_text(encoding="utf-8").replace(
        "{{CANONICAL_URL}}",
        html.escape(_canonical_url(canonical_path), quote=True),
    )
    content = content.replace(
        "{{SOCIAL_IMAGE_URL}}",
        html.escape(_canonical_url("/static/share-card.png"), quote=True),
    )
    content = content.replace(
        "{{SMARTLINK_URL}}",
        html.escape(ADSTERRA_SMARTLINK_URL, quote=True),
    )
    if sponsored_smartlink:
        content = content.replace(
            "</main>",
            f"{_sponsored_smartlink_markup()}</main>",
            1,
        )
    content = content.replace(
        "</head>",
        '  <script src="/static/i18n.js" defer></script>\n</head>',
        1,
    )
    return Response(content, media_type="text/html; charset=utf-8")


def _platform_listing_card(item: dict[str, Any], platform: str) -> str:
    listing_id = html.escape(item["id"], quote=True)
    title = html.escape(item["title"])
    description = html.escape(item["description"])
    category = html.escape(CATEGORIES.get(item["category"], item["category"]))
    kind = html.escape(KINDS.get(item["kind"], item["kind"]))
    language = html.escape(item["language"].upper())
    platform_name = html.escape(PLATFORMS[platform])
    return (
        f'<article class="listing-card platform-{platform}">'
        '<div class="listing-card-top">'
        f'<span class="platform-badge badge-{platform}">'
        f'<img src="/static/platforms/{platform}.svg" alt="" aria-hidden="true"></span>'
        f'<span class="listing-platform">{platform_name}</span>'
        f'<span class="listing-type">{kind}</span>'
        "</div>"
        f'<h3 class="listing-title"><a class="listing-title-link" data-i18n-preserve href="/listing/{listing_id}">{title}</a></h3>'
        f'<p class="listing-description" data-i18n-preserve>{description}</p>'
        '<div class="listing-tags">'
        f'<span class="listing-tag">{category}</span>'
        f'<span class="listing-tag">{language}</span>'
        "</div>"
        f'<a class="button button-primary listing-details" href="/listing/{listing_id}">View details <span aria-hidden="true">→</span></a>'
        "</article>"
    )


def _native_ad_markup() -> str:
    return (
        '<aside class="native-ad-slot" aria-label="Advertisement">'
        "<span>SPONSORED</span>"
        f'<script async fetchpriority="high" data-cfasync="false" src="{ADSTERRA_NATIVE_AD_SRC}"></script>'
        f'<div id="{ADSTERRA_NATIVE_AD_CONTAINER}"></div>'
        "</aside>"
    )


async def _platform_directory_page(
    platform: str,
    request: Request,
    period: ListingPeriod | None = None,
) -> Response:
    content = PLATFORM_PAGE_CONTENT[platform]
    listings, total = await database.list_listings(
        status="approved",
        adult_allowed=has_adult_access(request),
        platform=platform,
        submitted_after=_period_start(period),
        sort="newest" if period else "popular",
        limit=12,
    )
    canonical_path = f"/{platform}"
    canonical_url = _canonical_url(canonical_path)
    name = PLATFORMS[platform]
    listing_card_markup = [
        _platform_listing_card(item, platform) for item in listings
    ]
    if len(listing_card_markup) >= 6:
        cards_before_ad = random.randint(4, min(8, len(listing_card_markup) - 1))
        listing_card_markup.insert(cards_before_ad, _native_ad_markup())
    listing_cards = "".join(listing_card_markup)
    if not listings:
        listing_cards = (
            '<p class="platform-empty">No public communities are listed here yet. '
            "Check back later or explore another platform.</p>"
        )
    item_list = {
        "@context": "https://schema.org",
        "@type": "CollectionPage",
        "name": content["title"],
        "description": content["description"],
        "url": canonical_url,
        "mainEntity": {
            "@type": "ItemList",
            "itemListElement": [
                {
                    "@type": "ListItem",
                    "position": index,
                    "name": item["title"],
                    "url": _canonical_url(f"/listing/{item['id']}"),
                }
                for index, item in enumerate(listings, start=1)
            ],
        },
    }
    structured_data = json.dumps(item_list, ensure_ascii=False).replace(
        "<",
        "\\u003c",
    )
    platform_links = "".join(
        f'<a href="/{slug}">{html.escape(platform_name)}</a>'
        for slug, platform_name in PLATFORMS.items()
        if slug != platform
    )
    period_filters = _platform_period_filters(platform, period)
    more_listings_url = f"/?platform={platform}"
    if period:
        more_listings_url += f"&period={period}"
    more_listings_url += "#discover"
    template = (STATIC_DIR / "platform.html").read_text(encoding="utf-8")
    replacements = {
        "{{CANONICAL_URL}}": html.escape(canonical_url, quote=True),
        "{{SOCIAL_IMAGE_URL}}": html.escape(
            _canonical_url("/static/share-card.png"),
            quote=True,
        ),
        "{{PAGE_TITLE}}": html.escape(content["title"]),
        "{{META_DESCRIPTION}}": html.escape(content["description"], quote=True),
        "{{PLATFORM_NAME}}": html.escape(name),
        "{{PLATFORM_SLUG}}": platform,
        "{{PAGE_HEADING}}": html.escape(content["heading"]),
        "{{INTRO}}": html.escape(content["intro"]),
        "{{ABOUT_HEADING}}": html.escape(content["about_heading"]),
        "{{ABOUT_COPY}}": html.escape(content["about"]),
        "{{GUIDE_URL}}": f"/guides/{content['guide_slug']}",
        "{{GUIDE_LABEL}}": html.escape(f"Read our {name} guide"),
        "{{LISTING_HEADING}}": html.escape(
            f"Public {name} communities to explore"
        ),
        "{{LISTING_COUNT}}": f"{total:,}",
        "{{LISTING_CARDS}}": listing_cards,
        "{{PLATFORM_LINKS}}": platform_links,
        "{{MORE_LISTINGS_URL}}": more_listings_url,
        "{{PERIOD_FILTERS}}": period_filters,
        "{{STRUCTURED_DATA}}": structured_data,
    }
    template = re.sub(
        r"\{\{[A-Z_]+\}\}",
        lambda match: replacements[match.group(0)],
        template,
    )
    template = template.replace(
        "</head>",
        '  <script src="/static/i18n.js" defer></script>\n</head>',
        1,
    )
    return Response(template, media_type="text/html; charset=utf-8")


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
    return _html_page(
        GUIDE_DIR / f"{slug}.html",
        f"/guides/{slug}",
        sponsored_smartlink=slug not in {
            "adult-video-links-safety",
            "find-18-plus-channels-safely",
        },
    )


@app.get("/sitemap.xml", include_in_schema=False)
async def sitemap():
    paths = (
        "/",
        "/about",
        "/privacy",
        "/terms",
        "/guidelines",
        *(f"/{platform}" for platform in PLATFORM_PAGE_CONTENT),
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


@app.api_route("/healthz", methods=["GET", "HEAD"])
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
    period: ListingPeriod | None = None,
    sort: Literal["curated", "newest", "popular"] = "popular",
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
        submitted_after=_period_start(period),
        sort="newest" if period else sort,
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
    if (
        not item
        or item["status"] != "approved"
        or item["link_health"] == "broken"
    ):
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
    try:
        item = build_listing_submission(payload.model_dump())
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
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
