import asyncio

import pytest

from app import links
from app.links import LinkValidationError, check_link_reachability, validate_platform_url


@pytest.mark.parametrize(
    ("platform", "url"),
    [
        ("telegram", "https://t.me/community_name"),
        ("telegram", "https://t.me/+AbCdEf123"),
        ("whatsapp", "https://chat.whatsapp.com/AbCdEf123"),
        ("discord", "https://discord.gg/AbC123"),
        ("signal", "https://signal.group/#AbCdEf123"),
    ],
)
def test_accepts_supported_public_invite_formats(platform, url):
    assert validate_platform_url(platform, url).host


@pytest.mark.parametrize(
    ("platform", "url"),
    [
        ("telegram", "http://t.me/community_name"),
        ("telegram", "https://t.me.evil.example/community_name"),
        ("telegram", "https://user@t.me/community_name"),
        ("whatsapp", "https://chat.whatsapp.com:444/AbCdEf123"),
        ("discord", "https://discord.gg/"),
        ("signal", "https://signal.me/path/AbCdEf123"),
    ],
)
def test_rejects_unsupported_or_deceptive_links(platform, url):
    with pytest.raises(LinkValidationError):
        validate_platform_url(platform, url)


def test_reachability_pins_validated_ip_and_keeps_tls_hostname(monkeypatch):
    link = validate_platform_url("telegram", "https://t.me/community_name")
    calls = []

    class FakeReader:
        lines = iter((b"HTTP/1.1 204 No Content\r\n", b"Content-Length: 0\r\n", b"\r\n"))

        async def readline(self):
            return next(self.lines)

    class FakeWriter:
        def write(self, data):
            self.request = data

        async def drain(self):
            return None

        def close(self):
            return None

        async def wait_closed(self):
            return None

    async def fake_open_connection(host, port, **kwargs):
        calls.append((host, port, kwargs))
        return FakeReader(), FakeWriter()

    async def fake_resolve(host):
        return ["203.0.113.4"]

    monkeypatch.setattr(links, "_resolve_public_addresses", fake_resolve)
    monkeypatch.setattr(asyncio, "open_connection", fake_open_connection)

    result = asyncio.run(check_link_reachability(link))

    assert calls[0][0:2] == ("203.0.113.4", 443)
    assert calls[0][2]["server_hostname"] == "t.me"
    assert result == {"reachable": True, "status_code": 204, "result": "responded"}


def test_reachability_never_follows_redirects(monkeypatch):
    link = validate_platform_url("telegram", "https://t.me/community_name")

    class FakeReader:
        lines = iter((b"HTTP/1.1 302 Found\r\n", b"Location: https://127.0.0.1/\r\n", b"\r\n"))

        async def readline(self):
            return next(self.lines)

    class FakeWriter:
        def write(self, data):
            return None

        async def drain(self):
            return None

        def close(self):
            return None

        async def wait_closed(self):
            return None

    async def fake_open_connection(*args, **kwargs):
        return FakeReader(), FakeWriter()

    async def fake_resolve(host):
        return ["203.0.113.4"]

    monkeypatch.setattr(links, "_resolve_public_addresses", fake_resolve)
    monkeypatch.setattr(asyncio, "open_connection", fake_open_connection)

    result = asyncio.run(check_link_reachability(link))

    assert result == {
        "reachable": False,
        "status_code": 302,
        "result": "redirect_not_followed",
    }


def test_dns_with_private_addresses_is_rejected(monkeypatch):
    class FakeLoop:
        async def getaddrinfo(self, *args, **kwargs):
            return [("ipv4", None, None, None, ("127.0.0.1", 443))]

    monkeypatch.setattr(links.asyncio, "get_running_loop", lambda: FakeLoop())

    async def resolve():
        await links._resolve_public_addresses("t.me")

    with pytest.raises(LinkValidationError, match="non-public"):
        asyncio.run(resolve())
