import asyncio
import json
import re
import struct
import uuid
import xml.etree.ElementTree as ET

from fastapi.testclient import TestClient

import app.main as main
from app.catalog import DEFAULT_CHECKS
from app.database import Database


def test_sitemap_includes_all_guides_and_legal_pages(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "database", Database(str(tmp_path / "directory.db")))
    monkeypatch.setattr(main.settings, "public_base_url", "https://gather.example/")

    with TestClient(main.app) as client:
        response = client.get("/sitemap.xml")
        robots = client.get("/robots.txt")

    assert response.status_code == 200
    assert robots.status_code == 200
    assert robots.headers["content-type"].startswith("text/plain")
    assert robots.text == (
        "User-agent: *\n"
        "Allow: /\n"
        "Disallow: /api/\n"
        "Sitemap: https://gather.example/sitemap.xml\n"
    )
    root = ET.fromstring(response.content)
    namespace = {"s": "http://www.sitemaps.org/schemas/sitemap/0.9"}
    locations = {
        element.text
        for element in root.findall("s:url/s:loc", namespace)
    }
    expected_paths = {
        "/",
        "/about",
        "/privacy",
        "/terms",
        "/guidelines",
        *(f"/{platform}" for platform in main.PLATFORM_PAGE_CONTENT),
        *(f"/guides/{slug}" for slug in main.GUIDE_SLUGS),
    }
    assert locations == {f"https://gather.example{path}" for path in expected_paths}


def test_guides_have_unique_titles_descriptions_and_canonicals(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "database", Database(str(tmp_path / "directory.db")))
    monkeypatch.setattr(main.settings, "public_base_url", "https://gather.example")

    with TestClient(main.app) as client:
        for slug in main.GUIDE_SLUGS:
            response = client.get(f"/guides/{slug}")
            assert response.status_code == 200
            assert f'<link rel="canonical" href="https://gather.example/guides/{slug}">' in response.text
            assert '<meta name="description" content="' in response.text
            assert "<h1>" in response.text
            assert "{{CANONICAL_URL}}" not in response.text
            assert 'href="/guides/' not in response.text

        assert client.get("/guides/not-a-guide").status_code == 404


def test_platform_pages_have_unique_seo_metadata_and_structured_data(
    tmp_path,
    monkeypatch,
):
    monkeypatch.setattr(main, "database", Database(str(tmp_path / "directory.db")))
    monkeypatch.setattr(main.settings, "public_base_url", "https://gather.example")
    titles = set()
    descriptions = set()

    with TestClient(main.app) as client:
        assert set(main.PLATFORM_PAGE_CONTENT) == set(main.PLATFORMS)
        for platform, content in main.PLATFORM_PAGE_CONTENT.items():
            response = client.get(f"/{platform}")
            assert response.status_code == 200
            assert (
                f'<body class="platform-theme platform-theme-{platform}" '
                f'data-platform="{platform}">'
            ) in response.text
            assert f"<title>{content['title']}</title>" in response.text
            assert f"<h1>{content['heading']}</h1>" in response.text
            assert (
                f'<meta name="description" content="{content["description"]}">'
                in response.text
            )
            assert (
                f'<meta property="og:url" content="https://gather.example/{platform}">'
                in response.text
            )
            assert (
                '<meta property="og:image" '
                'content="https://gather.example/static/share-card.png">'
                in response.text
            )
            assert '<meta name="twitter:card" content="summary_large_image">' in response.text
            assert (
                f'<link rel="canonical" href="https://gather.example/{platform}">'
                in response.text
            )
            assert f'href="/{platform}?period=today"' in response.text
            assert f'href="/{platform}?period=week"' in response.text
            assert f'href="/{platform}?period=month"' in response.text
            assert f'href="/guides/{content["guide_slug"]}"' in response.text
            titles.add(content["title"])
            descriptions.add(content["description"])

            structured = re.search(
                r'<script type="application/ld\+json">(.*?)</script>',
                response.text,
            )
            assert structured is not None
            assert json.loads(structured.group(1))["@type"] == "CollectionPage"

        home = client.get("/")

    assert len(titles) == len(main.PLATFORM_PAGE_CONTENT)
    assert len(descriptions) == len(main.PLATFORM_PAGE_CONTENT)
    for platform in main.PLATFORM_PAGE_CONTENT:
        assert f'href="/{platform}"' in home.text


def test_adsterra_native_and_smartlink_placements(tmp_path, monkeypatch):
    database = Database(str(tmp_path / "directory.db"))
    monkeypatch.setattr(main, "database", database)

    async def create_listings():
        await database.initialize()
        for index in range(7):
            listing_id = str(uuid.uuid4())
            await database.create_listing(
                {
                    "id": listing_id,
                    "platform": "telegram",
                    "kind": "group",
                    "category": "technology",
                    "language": "en",
                    "url": f"https://t.me/native_test_{index}",
                    "host": "t.me",
                    "title": f"Native placement test {index}",
                    "description": "A technology community for this placement test.",
                    "is_adult": False,
                }
            )
            await database.review_listing(
                listing_id,
                action="approve",
                score=None,
                score_note="",
                is_verified=False,
                checks={key: True for key in DEFAULT_CHECKS},
                adult=False,
                category="technology",
            )

    asyncio.run(create_listings())
    with TestClient(main.app) as client:
        home = client.get("/")
        platform_page = client.get("/telegram")
        guide = client.get("/guides/find-chat-groups")
        adult_guide = client.get("/guides/adult-video-links-safety")
        metadata = client.get("/api/meta").json()
        app_script = client.get("/static/app.js").text
        native_placement_script = client.get("/static/native-ad.js").text

    smartlink = "https://asiaso.org/4/333c0ac1a5a451b354f8787da71e944a"
    native_banner = "https://brijmohan.org/21/0f66fc106451b8830806ffdb553be719"
    assert (
        f'href="{smartlink}" target="_blank" '
        'rel="sponsored nofollow noopener noreferrer"'
    ) in guide.text
    assert smartlink not in home.text
    assert smartlink not in adult_guide.text
    assert metadata.get("ads") is None
    assert native_banner in app_script
    assert "/static/native-ad.js" in home.text
    assert "/static/native-ad.js" in platform_page.text
    assert "sessionStorage" in native_placement_script
    native_position = platform_page.text.index(native_banner)
    cards_before_ad = platform_page.text[:native_position].count("</article>")
    assert 4 <= cards_before_ad <= 6
    assert platform_page.text.count('class="listing-card platform-telegram"') == 7
    assert "container-0f66fc106451b8830806ffdb553be719" in platform_page.text


def test_platform_pages_server_render_only_matching_approved_listings(
    tmp_path,
    monkeypatch,
):
    database = Database(str(tmp_path / "directory.db"))
    monkeypatch.setattr(main, "database", database)
    monkeypatch.setattr(main, "_submission_windows", {})

    with TestClient(main.app) as client:
        telegram = client.post(
            "/api/submissions",
            json={
                "platform": "telegram",
                "kind": "group",
                "category": "technology",
                "language": "en",
                "url": "https://t.me/platform_page_test",
                "title": "Telegram <strong>community</strong>",
                "description": "A Telegram listing visible on its platform page.",
            },
        )
        discord = client.post(
            "/api/submissions",
            json={
                "platform": "discord",
                "kind": "server",
                "category": "gaming",
                "language": "en",
                "url": "https://discord.gg/platformpagetest",
                "title": "Discord-only server",
                "description": "A Discord listing visible on its platform page.",
            },
        )
        assert telegram.status_code == 202
        assert discord.status_code == 202

    async def approve_submissions():
        for response, category in (
            (telegram, "technology"),
            (discord, "gaming"),
        ):
            await database.review_listing(
                response.json()["id"],
                action="approve",
                score=None,
                score_note="",
                is_verified=False,
                checks={key: True for key in DEFAULT_CHECKS},
                adult=False,
                category=category,
            )

    asyncio.run(approve_submissions())

    with TestClient(main.app) as client:
        telegram_page = client.get("/telegram")
        discord_page = client.get("/discord")

    assert "Telegram &lt;strong&gt;community&lt;/strong&gt;" in telegram_page.text
    assert "Discord-only server" not in telegram_page.text
    assert "Telegram <strong>community</strong>" not in telegram_page.text
    assert "Discord-only server" in discord_page.text
    assert 'class="listing-card platform-telegram"' in telegram_page.text
    assert 'class="listing-card platform-discord"' in discord_page.text
    assert "Telegram <strong>community</strong>" not in discord_page.text
    assert "href=\"/?platform=telegram#discover\"" in telegram_page.text
    structured = re.search(
        r'<script type="application/ld\+json">(.*?)</script>',
        telegram_page.text,
    )
    assert structured is not None
    listing_name = json.loads(structured.group(1))["mainEntity"][
        "itemListElement"
    ][0]["name"]
    assert listing_name == "Telegram <strong>community</strong>"


def test_guides_are_not_linked_from_home_but_are_crawlable(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "database", Database(str(tmp_path / "directory.db")))

    with TestClient(main.app) as client:
        home = client.get("/")
        robots = client.get("/robots.txt")

    assert home.status_code == 200
    assert "/guides/" not in home.text
    assert "/privacy" in home.text
    assert "/terms" in home.text
    assert robots.status_code == 200
    assert "Allow: /" in robots.text
    assert "Disallow: /api/" in robots.text
    assert "Sitemap: " in robots.text


def test_home_privacy_and_terms_have_search_metadata(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "database", Database(str(tmp_path / "directory.db")))
    monkeypatch.setattr(main.settings, "public_base_url", "https://gather.example")

    with TestClient(main.app) as client:
        home = client.get("/")
        privacy = client.get("/privacy")
        terms = client.get("/terms")

    assert 'rel="canonical" href="https://gather.example/"' in home.text
    assert "Find Chat Groups and Communities" in home.text
    assert (
        '<meta property="og:image" '
        'content="https://gather.example/static/share-card.png">'
        in home.text
    )
    assert '<meta name="twitter:card" content="summary_large_image">' in home.text
    assert "<h1>Privacy policy</h1>" in privacy.text
    assert "<h1>Terms of use</h1>" in terms.text
    assert 'rel="canonical" href="https://gather.example/privacy"' in privacy.text


def test_social_share_card_is_served_as_1200_by_630_png(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "database", Database(str(tmp_path / "directory.db")))

    with TestClient(main.app) as client:
        response = client.get("/static/share-card.png")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("image/png")
    assert response.content.startswith(b"\x89PNG\r\n\x1a\n")
    assert struct.unpack(">II", response.content[16:24]) == (1200, 630)


def test_google_site_verification_file_is_served_from_root(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "database", Database(str(tmp_path / "directory.db")))

    with TestClient(main.app) as client:
        response = client.get("/googlec2c76dcefaf4640e.html")

    assert response.status_code == 200
    assert response.content == main.GOOGLE_VERIFICATION_FILE.read_bytes()


def test_yandex_site_verification_file_is_served_from_root(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "database", Database(str(tmp_path / "directory.db")))

    with TestClient(main.app) as client:
        response = client.get("/yandex_673054a44074aca1.html")

    assert response.status_code == 200
    assert response.content == main.YANDEX_VERIFICATION_FILE.read_bytes()
