import asyncio
import ipaddress
import re
import ssl
import socket
from dataclasses import dataclass
from urllib.parse import quote, urlsplit, urlunsplit

from app.catalog import PLATFORM_HOSTS

MAX_URL_LENGTH = 2_000
MAX_CHECK_BYTES = 8_192
CHECK_TIMEOUT_SECONDS = 4.0
USERNAME_PATTERN = re.compile(r"^[A-Za-z0-9_]{5,32}$")
INVITE_PATTERN = re.compile(r"^[A-Za-z0-9_-]{6,128}$")
DISCORD_INVITE_PATTERN = re.compile(r"^[A-Za-z0-9_-]{2,96}$")
WHATSAPP_CHANNEL_PATTERN = re.compile(r"^[A-Za-z0-9_-]{5,128}$")
TELEGRAM_RESERVED_PATHS = {
    "addstickers",
    "login",
    "proxy",
    "socks",
    "share",
    "iv",
    "setlanguage",
}


class LinkValidationError(ValueError):
    pass


@dataclass(frozen=True)
class ValidatedLink:
    platform: str
    url: str
    host: str


def validate_platform_url(platform: str, raw_url: str) -> ValidatedLink:
    if platform not in PLATFORM_HOSTS:
        raise LinkValidationError("Choose a supported platform.")
    if not isinstance(raw_url, str) or len(raw_url) > MAX_URL_LENGTH:
        raise LinkValidationError("The link is too long.")
    candidate = raw_url.strip()
    if any(ord(char) < 32 or ord(char) == 127 for char in candidate):
        raise LinkValidationError("The link contains unsupported characters.")
    try:
        parsed = urlsplit(candidate)
        host = (parsed.hostname or "").lower().rstrip(".")
        port = parsed.port
    except ValueError as exc:
        raise LinkValidationError("Enter a valid HTTPS link.") from exc
    if (
        parsed.scheme.lower() != "https"
        or not host
        or host not in PLATFORM_HOSTS[platform]
        or parsed.username is not None
        or parsed.password is not None
        or port not in (None, 443)
        or not parsed.path.startswith("/")
        or "\\" in parsed.path
    ):
        raise LinkValidationError("This does not match a supported public platform link.")

    path = parsed.path
    if platform == "telegram":
        segments = [segment for segment in path.split("/") if segment]
        valid = False
        if len(segments) == 1:
            segment = segments[0]
            if segment.startswith("+"):
                valid = bool(INVITE_PATTERN.fullmatch(segment[1:]))
            elif segment == "joinchat":
                valid = False
            elif segment not in TELEGRAM_RESERVED_PATHS:
                valid = bool(USERNAME_PATTERN.fullmatch(segment))
        elif len(segments) == 2:
            first, second = segments
            if first == "joinchat":
                valid = bool(INVITE_PATTERN.fullmatch(second))
            elif first == "s":
                valid = bool(USERNAME_PATTERN.fullmatch(second))
        if not valid:
            raise LinkValidationError("That Telegram group, channel, or bot link format is not supported.")
    elif platform == "whatsapp":
        segments = [segment for segment in path.split("/") if segment]
        valid = False
        if host == "chat.whatsapp.com":
            valid = len(segments) == 1 and bool(INVITE_PATTERN.fullmatch(segments[0]))
        elif host in {"whatsapp.com", "www.whatsapp.com"}:
            valid = (
                len(segments) >= 2
                and segments[0] == "channel"
                and bool(WHATSAPP_CHANNEL_PATTERN.fullmatch(segments[1]))
            )
        elif host == "wa.me":
            valid = len(segments) == 1 and segments[0].isdigit() and 7 <= len(segments[0]) <= 20
        if not valid:
            raise LinkValidationError("That WhatsApp group, channel, or chat link format is not supported.")
    elif platform == "discord":
        segments = [segment for segment in path.split("/") if segment]
        if host == "discord.gg":
            valid = len(segments) == 1 and bool(DISCORD_INVITE_PATTERN.fullmatch(segments[0]))
        else:
            valid = (
                len(segments) == 2
                and segments[0] == "invite"
                and bool(DISCORD_INVITE_PATTERN.fullmatch(segments[1]))
            ) or (
                len(segments) >= 2
                and segments[0] == "servers"
                and all(re.fullmatch(r"[A-Za-z0-9_-]{1,128}", item) for item in segments[1:])
            )
        if not valid:
            raise LinkValidationError("That Discord server invite link format is not supported.")
    elif platform == "signal":
        fragment = parsed.fragment
        if not fragment or len(fragment) > 512 or not re.fullmatch(r"[A-Za-z0-9_+./=-]+", fragment):
            raise LinkValidationError("That Signal invite link format is not supported.")
        if path not in {"", "/"}:
            raise LinkValidationError("That Signal invite link format is not supported.")

    canonical = urlunsplit(
        (
            "https",
            host,
            parsed.path,
            parsed.query,
            parsed.fragment,
        )
    )
    return ValidatedLink(platform=platform, url=canonical, host=host)


async def resolve_public_addresses(
    host: str,
    *,
    timeout: float = CHECK_TIMEOUT_SECONDS,
) -> list[str]:
    loop = asyncio.get_running_loop()
    try:
        results = await asyncio.wait_for(
            loop.getaddrinfo(host, 443, type=socket.SOCK_STREAM),
            timeout=timeout,
        )
    except (OSError, asyncio.TimeoutError) as exc:
        raise LinkValidationError("The platform host could not be checked right now.") from exc
    addresses = sorted({result[4][0] for result in results})
    if not addresses:
        raise LinkValidationError("The platform host did not resolve to a public address.")
    for address in addresses:
        ip = ipaddress.ip_address(address)
        if not ip.is_global:
            raise LinkValidationError("The platform host resolved to a non-public address.")
    return addresses


async def check_link_reachability(
    link: ValidatedLink,
) -> dict[str, str | int | bool]:
    try:
        addresses = await resolve_public_addresses(link.host)
        parsed = urlsplit(link.url)
        target = quote(parsed.path or "/", safe="/%:@!$&'()*+,;=-._~")
        if parsed.query:
            target += "?" + quote(parsed.query, safe="/?@!$&'()*+,;=:-._~%")
        async with asyncio.timeout(CHECK_TIMEOUT_SECONDS):
            for address in addresses:
                writer = None
                try:
                    reader, writer = await asyncio.open_connection(
                        address,
                        443,
                        ssl=ssl.create_default_context(),
                        server_hostname=link.host,
                        limit=MAX_CHECK_BYTES,
                    )
                    writer.write(
                        f"GET {target} HTTP/1.1\r\n"
                        f"Host: {link.host}\r\n"
                        "Accept: text/html,application/xhtml+xml\r\n"
                        "Range: bytes=0-8191\r\n"
                        "User-Agent: GatherLinkCheck/1.0\r\n"
                        "Connection: close\r\n\r\n".encode("ascii")
                    )
                    await writer.drain()
                    status_line = await reader.readline()
                    match = re.fullmatch(rb"HTTP/1\.[01] ([0-9]{3})(?: [^\r\n]*)?\r\n", status_line)
                    if match is None:
                        raise OSError("Invalid HTTP response status.")
                    header_bytes = len(status_line)
                    while True:
                        line = await reader.readline()
                        header_bytes += len(line)
                        if header_bytes > MAX_CHECK_BYTES or not line.endswith(b"\r\n"):
                            raise OSError("Invalid or oversized HTTP response headers.")
                        if line == b"\r\n":
                            break
                    status_code = int(match.group(1))
                    if 300 <= status_code < 400:
                        return {
                            "reachable": False,
                            "status_code": status_code,
                            "result": "redirect_not_followed",
                        }
                    return {
                        "reachable": 200 <= status_code < 300,
                        "status_code": status_code,
                        "result": "responded" if 200 <= status_code < 300 else "http_error",
                    }
                except (OSError, ssl.SSLError, asyncio.TimeoutError):
                    continue
                finally:
                    if writer is not None:
                        writer.close()
                        try:
                            await writer.wait_closed()
                        except OSError:
                            pass
    except (OSError, ssl.SSLError, asyncio.TimeoutError, LinkValidationError):
        pass
    return {
        "reachable": False,
        "status_code": 0,
        "result": "temporarily_unavailable",
    }
