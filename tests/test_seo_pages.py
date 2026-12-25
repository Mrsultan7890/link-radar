import xml.etree.ElementTree as ET

from fastapi.testclient import TestClient

import app.main as main
from app.database import Database


def test_sitemap_includes_all_guides_and_legal_pages(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "database", Database(str(tmp_path / "directory.db")))
    monkeypatch.setattr(main.settings, "public_base_url", "https://gather.example/")

    with TestClient(main.app) as client:
        response = client.get("/sitemap.xml")

    assert response.status_code == 200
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
    assert "<h1>Privacy policy</h1>" in privacy.text
    assert "<h1>Terms of use</h1>" in terms.text
    assert 'rel="canonical" href="https://gather.example/privacy"' in privacy.text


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
