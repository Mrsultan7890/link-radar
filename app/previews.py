import asyncio
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
import logging
import re
import sqlite3
import ssl
from urllib.parse import quote, urljoin, urlsplit, urlunsplit

from app.catalog import PLATFORM_HOSTS
from app.database import Database, database, now_iso
from app.links import (
    LinkValidationError,
    ValidatedLink,
    resolve_public_addresses,
    validate_platform_url,
)

MAX_PREVIEW_URL_LENGTH = 2_048
MAX_PREVIEW_HEADER_BYTES = 16 * 1_024
MAX_PREVIEW_BODY_BYTES = 64 * 1_024
MAX_PREVIEW_REDIRECTS = 3
PREVIEW_CONNECT_TIMEOUT_SECONDS = 4.0
PREVIEW_TOTAL_TIMEOUT_SECONDS = 12.0
PREVIEW_REFRESH_INTERVAL = timedelta(hours=24)
PREVIEW_BATCH_SIZE = 5
PREVIEW_POLL_SECONDS = 30
PREVIEW_DNS_TIMEOUT_SECONDS = 6.0

PLATFORM_IMAGE_HOSTS = {
    "telegram": ("telesco.pe", "telegram.org"),
    "whatsapp": ("whatsapp.com", "whatsapp.net", "fbcdn.net", "fbsbx.com"),
    "discord": ("discord.com", "discordapp.com", "discordapp.net"),
    "signal": ("signal.org", "signal.group", "signal.me"),
}

_STATUS_PATTERN = re.compile(rb"HTTP/1\.[01] ([0-9]{3})(?: [^\r\n]*)?\r\n")
_REDIRECT_STATUSES = {301, 302, 303, 307, 308}
_GENERIC_TELEGRAM_IMAGES = {"/img/t_logo_2x.png"}
logger = logging.getLogger(__name__)


class PreviewFetchError(RuntimeError):
    pass


class _OpenGraphImageParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.open_graph_images: list[str] = []
        self.twitter_images: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() != "meta":
            return
        values = {key.lower(): value or "" for key, value in attrs}
        property_name = values.get("property", "").lower()
        name = values.get("name", "").lower()
        content = values.get("content", "").strip()
        if not content:
            return
        if property_name in {"og:image", "og:image:url", "og:image:secure_url"}:
            self.open_graph_images.append(content)
        elif name in {"twitter:image", "twitter:image:src"}:
            self.twitter_images.append(content)


def is_allowed_preview_image_url(platform: str, image_url: str | None) -> bool:
    if (
        platform not in PLATFORM_IMAGE_HOSTS
        or not isinstance(image_url, str)
        or not image_url
        or len(image_url) > MAX_PREVIEW_URL_LENGTH
    ):
        return False
    try:
        parsed = urlsplit(image_url)
        host = (parsed.hostname or "").lower().rstrip(".")
        port = parsed.port
    except ValueError:
        return False
    if (
        parsed.scheme.lower() != "https"
        or not host
        or parsed.username is not None
        or parsed.password is not None
        or port not in (None, 443)
    ):
        return False

    allowed_suffixes = (*PLATFORM_HOSTS[platform], *PLATFORM_IMAGE_HOSTS[platform])
    if not any(host == suffix or host.endswith(f".{suffix}") for suffix in allowed_suffixes):
        return False
    if platform == "telegram" and host == "telegram.org" and parsed.path in _GENERIC_TELEGRAM_IMAGES:
        return False
    if (
        platform == "whatsapp"
        and host == "static.whatsapp.net"
        and parsed.path.startswith("/rsrc.php/")
    ):
        return False
    if (
        platform == "signal"
        and host == "signal.group"
        and parsed.path == "/assets/images/og/og-image.png"
    ):
        return False
    if (
        platform == "discord"
        and host in {"cdn.discordapp.com", "media.discordapp.net"}
        and parsed.path.startswith("/embed/avatars/")
    ):
        return False
    return True


def extract_preview_image(platform: str, page_url: str, document: str) -> str | None:
    parser = _OpenGraphImageParser()
    parser.feed(document)
    candidates = (*parser.open_graph_images, *parser.twitter_images)
    for candidate in candidates:
        image_url = urljoin(page_url, candidate)
        if is_allowed_preview_image_url(platform, image_url):
            return image_url
    return None


def _validated_page_url(platform: str, raw_url: str) -> str | None:
    try:
        parsed = urlsplit(raw_url)
        host = (parsed.hostname or "").lower().rstrip(".")
        port = parsed.port
    except ValueError:
        return None
    if (
        platform not in PLATFORM_HOSTS
        or parsed.scheme.lower() != "https"
        or host not in PLATFORM_HOSTS[platform]
        or parsed.username is not None
        or parsed.password is not None
        or port not in (None, 443)
        or len(raw_url) > MAX_PREVIEW_URL_LENGTH
    ):
        return None
    return urlunsplit(("https", host, parsed.path or "/", parsed.query, ""))


async def _read_chunked_body(reader: asyncio.StreamReader) -> bytes:
    body = bytearray()
    while len(body) <= MAX_PREVIEW_BODY_BYTES:
        line = await reader.readline()
        if len(line) > 128 or not line.endswith(b"\r\n"):
            raise PreviewFetchError("Invalid chunked preview response.")
        try:
            chunk_size = int(line.split(b";", 1)[0].strip(), 16)
        except ValueError as exc:
            raise PreviewFetchError("Invalid chunked preview response.") from exc
        if chunk_size < 0:
            raise PreviewFetchError("Invalid chunked preview response.")
        if chunk_size == 0:
            trailer_bytes = 0
            while True:
                trailer = await reader.readline()
                trailer_bytes += len(trailer)
                if trailer_bytes > MAX_PREVIEW_HEADER_BYTES or not trailer.endswith(b"\r\n"):
                    raise PreviewFetchError("Invalid chunked preview trailers.")
                if trailer == b"\r\n":
                    return bytes(body)
        remaining = MAX_PREVIEW_BODY_BYTES + 1 - len(body)
        body.extend(await reader.readexactly(min(chunk_size, remaining)))
        if chunk_size > remaining:
            return bytes(body[:MAX_PREVIEW_BODY_BYTES])
        if await reader.readexactly(2) != b"\r\n":
            raise PreviewFetchError("Invalid chunked preview response.")
    return bytes(body[:MAX_PREVIEW_BODY_BYTES])


async def _read_response_body(
    reader: asyncio.StreamReader,
    headers: dict[str, str],
) -> bytes:
    if headers.get("content-encoding", "identity").lower() != "identity":
        raise PreviewFetchError("Compressed preview responses are not supported.")
    transfer_encoding = headers.get("transfer-encoding", "").lower()
    content_length = headers.get("content-length")
    if transfer_encoding and content_length:
        raise PreviewFetchError("Ambiguous preview response framing.")
    if transfer_encoding:
        if transfer_encoding != "chunked":
            raise PreviewFetchError("Unsupported preview response framing.")
        return await _read_chunked_body(reader)
    if content_length is not None:
        try:
            declared_length = int(content_length)
        except ValueError as exc:
            raise PreviewFetchError("Invalid preview response length.") from exc
        if declared_length < 0:
            raise PreviewFetchError("Invalid preview response length.")
        return await reader.readexactly(min(declared_length, MAX_PREVIEW_BODY_BYTES))

    body = bytearray()
    while len(body) <= MAX_PREVIEW_BODY_BYTES:
        chunk = await reader.read(
            min(8 * 1_024, MAX_PREVIEW_BODY_BYTES + 1 - len(body))
        )
        if not chunk:
            break
        body.extend(chunk)
    return bytes(body[:MAX_PREVIEW_BODY_BYTES])


async def _request_pinned(host: str, address: str, target: str) -> tuple[int, dict[str, str], bytes]:
    writer = None
    try:
        async with asyncio.timeout(PREVIEW_CONNECT_TIMEOUT_SECONDS):
            reader, writer = await asyncio.open_connection(
                address,
                443,
                ssl=ssl.create_default_context(),
                server_hostname=host,
                limit=MAX_PREVIEW_HEADER_BYTES,
            )
            writer.write(
                f"GET {target} HTTP/1.1\r\n"
                f"Host: {host}\r\n"
                "Accept: text/html,application/xhtml+xml;q=0.9\r\n"
                "Accept-Encoding: identity\r\n"
                f"Range: bytes=0-{MAX_PREVIEW_BODY_BYTES - 1}\r\n"
                "User-Agent: GatherLinkPreview/1.0\r\n"
                "Connection: close\r\n\r\n".encode("ascii")
            )
            await writer.drain()
            status_line = await reader.readline()
            match = _STATUS_PATTERN.fullmatch(status_line)
            if match is None:
                raise PreviewFetchError("Invalid preview response status.")
            status = int(match.group(1))
            headers: dict[str, str] = {}
            header_bytes = len(status_line)
            while True:
                line = await reader.readline()
                header_bytes += len(line)
                if (
                    header_bytes > MAX_PREVIEW_HEADER_BYTES
                    or not line.endswith(b"\r\n")
                ):
                    raise PreviewFetchError("Invalid or oversized preview headers.")
                if line == b"\r\n":
                    break
                try:
                    name, value = line.decode("latin-1").split(":", 1)
                except ValueError as exc:
                    raise PreviewFetchError("Invalid preview response header.") from exc
                key = name.strip().lower()
                value = value.strip()
                if not key:
                    raise PreviewFetchError("Ambiguous preview response header.")
                if key in {
                    "content-length",
                    "content-type",
                    "content-encoding",
                    "transfer-encoding",
                    "location",
                }:
                    if key in headers and headers[key].lower() != value.lower():
                        raise PreviewFetchError("Ambiguous preview response header.")
                    headers[key] = value
            if status in _REDIRECT_STATUSES or not 200 <= status < 300:
                return status, headers, b""
            content_type = headers.get("content-type", "").split(";", 1)[0].strip().lower()
            if content_type not in {"text/html", "application/xhtml+xml"}:
                return status, headers, b""
            body = await _read_response_body(reader, headers)
            return status, headers, body
    except PreviewFetchError:
        raise
    except (OSError, ssl.SSLError, asyncio.TimeoutError, asyncio.IncompleteReadError, ValueError) as exc:
        raise PreviewFetchError("The platform preview could not be fetched safely.") from exc
    finally:
        if writer is not None:
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass


async def _fetch_preview_document(link: ValidatedLink) -> tuple[str, str] | None:
    current_url = link.url
    visited: set[str] = set()
    try:
        async with asyncio.timeout(PREVIEW_TOTAL_TIMEOUT_SECONDS):
            for redirect_number in range(MAX_PREVIEW_REDIRECTS + 1):
                page_url = _validated_page_url(link.platform, current_url)
                if page_url is None or page_url in visited:
                    return None
                visited.add(page_url)
                parsed = urlsplit(page_url)
                host = parsed.hostname
                if host is None:
                    return None
                try:
                    addresses = await resolve_public_addresses(
                        host,
                        timeout=PREVIEW_DNS_TIMEOUT_SECONDS,
                    )
                except LinkValidationError as exc:
                    raise PreviewFetchError("The platform host failed its public-address check.") from exc
                target = quote(parsed.path or "/", safe="/%:@!$&'()*+,;=-._~")
                if parsed.query:
                    target += "?" + quote(parsed.query, safe="/?@!$&'()*+,;=:-._~%")
                response = None
                last_error = None
                for address in addresses:
                    try:
                        response = await _request_pinned(host, address, target)
                        break
                    except PreviewFetchError as exc:
                        last_error = exc
                if response is None:
                    raise last_error or PreviewFetchError("The platform preview could not be fetched.")
                status, headers, body = response
                if status in _REDIRECT_STATUSES:
                    location = headers.get("location")
                    if not location or redirect_number >= MAX_PREVIEW_REDIRECTS:
                        return None
                    current_url = urljoin(page_url, location)
                    if _validated_page_url(link.platform, current_url) is None:
                        return None
                    continue
                if status not in {200, 206}:
                    return None
                return page_url, body.decode("utf-8", errors="replace")
    except asyncio.TimeoutError as exc:
        raise PreviewFetchError("The platform preview timed out.") from exc
    return None


async def fetch_preview_image(link: ValidatedLink) -> str | None:
    try:
        validated = validate_platform_url(link.platform, link.url)
    except LinkValidationError as exc:
        raise PreviewFetchError("The submitted platform URL is not valid.") from exc
    document = await _fetch_preview_document(validated)
    if document is None:
        return None
    page_url, html_document = document
    return extract_preview_image(link.platform, page_url, html_document)


async def preview_worker(database_instance: Database = database) -> None:
    while True:
        try:
            cutoff = (
                datetime.now(timezone.utc) - PREVIEW_REFRESH_INTERVAL
            ).isoformat(timespec="seconds")
            candidates = await database_instance.preview_candidates(
                checked_before=cutoff,
                limit=PREVIEW_BATCH_SIZE,
            )
            for listing in candidates:
                image_url = None
                try:
                    link = validate_platform_url(listing["platform"], listing["url"])
                    image_url = await fetch_preview_image(link)
                except (LinkValidationError, PreviewFetchError) as exc:
                    logger.info(
                        "Preview metadata unavailable for listing %s (%s)",
                        listing["id"],
                        type(exc).__name__,
                    )
                await database_instance.set_listing_preview(
                    listing["id"],
                    image_url=image_url,
                    checked_at=now_iso(),
                )
        except asyncio.CancelledError:
            raise
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc).lower():
                raise
            logger.warning("Preview worker database is locked; retrying.")
        await asyncio.sleep(PREVIEW_POLL_SECONDS)
