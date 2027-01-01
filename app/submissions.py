import re
import uuid
from collections.abc import Mapping
from typing import Any

from app.catalog import CATEGORIES, KINDS, PLATFORMS
from app.links import validate_platform_url

LANGUAGE_PATTERN = re.compile(r"^[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})?$")


def build_listing_submission(payload: Mapping[str, Any]) -> dict[str, Any]:
    platform = payload.get("platform")
    kind = payload.get("kind")
    category = payload.get("category")
    language = payload.get("language")
    url = payload.get("url")
    title = payload.get("title")
    description = payload.get("description", "")
    is_adult = payload.get("is_adult", False)

    if not isinstance(platform, str) or platform not in PLATFORMS:
        raise ValueError("Choose a supported platform.")
    if not isinstance(kind, str) or kind not in KINDS:
        raise ValueError("Choose a listing type.")
    if not isinstance(category, str) or category not in CATEGORIES:
        raise ValueError("Choose a listed category.")
    if (
        not isinstance(language, str)
        or not 2 <= len(language) <= 16
        or not LANGUAGE_PATTERN.fullmatch(language)
    ):
        raise ValueError("Enter a language code like en or hi.")
    if not isinstance(url, str) or not 8 <= len(url) <= 2_000:
        raise ValueError("Enter a valid HTTPS link.")
    if not isinstance(title, str):
        raise ValueError("Enter a title.")
    title = title.strip()
    if not 2 <= len(title) <= 72:
        raise ValueError("The title must be 2–72 characters.")
    if not isinstance(description, str):
        raise ValueError("Enter a valid description.")
    description = description.strip()
    if len(description) > 280:
        raise ValueError("The description must be 280 characters or fewer.")
    if not isinstance(is_adult, bool):
        raise ValueError("Choose whether this community is intended for adults.")

    link = validate_platform_url(platform, url)
    is_adult = is_adult or category == "adult"
    return {
        "id": str(uuid.uuid4()),
        "platform": platform,
        "kind": kind,
        "category": "adult" if is_adult else category,
        "language": language.lower(),
        "url": link.url,
        "host": link.host,
        "title": title,
        "description": description,
        "is_adult": is_adult,
    }
