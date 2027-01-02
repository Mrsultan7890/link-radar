import asyncio
import sqlite3

import pytest

from app import previews
from app.links import validate_platform_url


def test_preview_worker_retries_when_database_is_locked(monkeypatch, caplog):
    class LockedOnceDatabase:
        def __init__(self):
            self.calls = 0

        async def preview_candidates(self, *, checked_before, limit):
            self.calls += 1
            if self.calls == 1:
                raise sqlite3.OperationalError("database is locked")
            return []

    database = LockedOnceDatabase()
    sleeps = 0

    async def stop_after_retry(_seconds):
        nonlocal sleeps
        sleeps += 1
        if sleeps == 2:
            raise asyncio.CancelledError

    monkeypatch.setattr(previews.asyncio, "sleep", stop_after_retry)

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(previews.preview_worker(database))

    assert database.calls == 2
    assert "Preview worker database is locked; retrying." in caplog.text


@pytest.mark.parametrize(
    ("platform", "image_url"),
    [
        ("telegram", "https://cdn5.telesco.pe/file/group.jpg"),
        ("whatsapp", "https://pps.whatsapp.net/group.jpg"),
        ("discord", "https://cdn.discordapp.com/icons/123/group.png"),
        ("signal", "https://cdn.signal.org/group.jpg"),
    ],
)
def test_extracts_platform_preview_images(platform, image_url):
    document = f'<meta property="og:image" content="{image_url}">'

    assert previews.extract_preview_image(
        platform,
        "https://t.me/community_name",
        document,
    ) == image_url


def test_uses_twitter_image_as_fallback():
    document = '<meta name="twitter:image" content="https://cdn5.telesco.pe/group.jpg">'

    assert previews.extract_preview_image(
        "telegram",
        "https://t.me/community_name",
        document,
    ) == "https://cdn5.telesco.pe/group.jpg"


@pytest.mark.parametrize(
    ("platform", "image_url"),
    [
        ("telegram", "https://attacker.example/tracker.jpg"),
        ("telegram", "http://cdn5.telesco.pe/group.jpg"),
        ("telegram", "https://user@cdn5.telesco.pe/group.jpg"),
        ("telegram", "https://telegram.org/img/t_logo_2x.png"),
        ("whatsapp", "https://static.whatsapp.net/rsrc.php/v4/yO/r/default.png"),
        ("signal", "https://signal.group/assets/images/og/og-image.png"),
    ],
)
def test_ignores_untrusted_or_platform_default_preview_images(platform, image_url):
    document = f'<meta property="og:image" content="{image_url}">'

    assert previews.extract_preview_image(
        platform,
        "https://t.me/community_name",
        document,
    ) is None


def _http_response(status, headers, body=b""):
    entries = headers.items() if hasattr(headers, "items") else headers
    header_text = "".join(f"{key}: {value}\r\n" for key, value in entries)
    return (
        f"HTTP/1.1 {status}\r\n{header_text}\r\n".encode("ascii")
        + body
    )


def _fake_connection(response, calls):
    async def open_connection(host, port, **kwargs):
        calls.append((host, port, kwargs))
        reader = asyncio.StreamReader()
        reader.feed_data(response)
        reader.feed_eof()

        class FakeWriter:
            request = b""

            def write(self, data):
                self.request += data

            async def drain(self):
                return None

            def close(self):
                return None

            async def wait_closed(self):
                return None

        writer = FakeWriter()
        calls[-1] = (*calls[-1], writer)
        return reader, writer

    return open_connection


def test_fetches_metadata_over_pinned_platform_tls(monkeypatch):
    image_url = "https://cdn5.telesco.pe/file/group.jpg"
    body = f'<meta property="og:image" content="{image_url}">'.encode()
    response = _http_response(
        "200 OK",
        [
            ("Content-Type", "text/html; charset=utf-8"),
            ("Content-Length", str(len(body))),
            ("Set-Cookie", "one=1"),
            ("Set-Cookie", "two=2"),
        ],
        body,
    )
    calls = []

    async def resolve_public_addresses(host, *, timeout):
        assert host == "t.me"
        assert timeout == previews.PREVIEW_DNS_TIMEOUT_SECONDS
        return ["203.0.113.4"]

    monkeypatch.setattr(previews, "resolve_public_addresses", resolve_public_addresses)
    monkeypatch.setattr(asyncio, "open_connection", _fake_connection(response, calls))
    link = validate_platform_url("telegram", "https://t.me/friend_valley")

    result = asyncio.run(previews.fetch_preview_image(link))

    assert result == image_url
    assert calls[0][0:2] == ("203.0.113.4", 443)
    assert calls[0][2]["server_hostname"] == "t.me"
    assert b"GET /friend_valley HTTP/1.1" in calls[0][3].request
    assert b"Range: bytes=0-65535" in calls[0][3].request


def test_does_not_follow_redirects_to_unapproved_hosts(monkeypatch):
    response = _http_response(
        "302 Found",
        {"Location": "https://attacker.example/image"},
    )
    calls = []

    async def resolve_public_addresses(host, *, timeout):
        return ["203.0.113.4"]

    monkeypatch.setattr(previews, "resolve_public_addresses", resolve_public_addresses)
    monkeypatch.setattr(asyncio, "open_connection", _fake_connection(response, calls))
    link = validate_platform_url("telegram", "https://t.me/friend_valley")

    assert asyncio.run(previews.fetch_preview_image(link)) is None
    assert len(calls) == 1


def test_follows_redirects_only_within_the_platform_allowlist(monkeypatch):
    page_body = b'<meta property="og:image" content="https://cdn.discordapp.com/icons/123/group.png">'
    responses = {
        "discord.gg": _http_response(
            "302 Found",
            {"Location": "https://discord.com/invite/AbC123"},
        ),
        "discord.com": _http_response(
            "200 OK",
            {
                "Content-Type": "text/html",
                "Content-Length": str(len(page_body)),
            },
            page_body,
        ),
    }
    calls = []

    async def resolve_public_addresses(host, *, timeout):
        return ["203.0.113.4"]

    async def open_connection(host, port, **kwargs):
        calls.append((host, port, kwargs))
        reader = asyncio.StreamReader()
        reader.feed_data(responses[kwargs["server_hostname"]])
        reader.feed_eof()

        class FakeWriter:
            def write(self, data):
                return None

            async def drain(self):
                return None

            def close(self):
                return None

            async def wait_closed(self):
                return None

        return reader, FakeWriter()

    monkeypatch.setattr(previews, "resolve_public_addresses", resolve_public_addresses)
    monkeypatch.setattr(asyncio, "open_connection", open_connection)
    link = validate_platform_url("discord", "https://discord.gg/AbC123")

    result = asyncio.run(previews.fetch_preview_image(link))

    assert result == "https://cdn.discordapp.com/icons/123/group.png"
    assert [call[2]["server_hostname"] for call in calls] == ["discord.gg", "discord.com"]
