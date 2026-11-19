"""Outbound boundary for news responses.

An article leaves this service only as its title, a short snippet, the article
link and thumbnail hotlinks to the publisher's own image. Article bodies and
excerpts of them stay internal (Decisions input, result cache, approved
history) and are removed from every response copy built here.
"""
from __future__ import annotations

from copy import deepcopy
from typing import Mapping
from urllib.parse import urlsplit

PUBLIC_SNIPPET_CHARS = 200
# Keys whose values are an article body or excerpts taken from it.
BODY_KEYS = frozenset({
    "article_text_preview", "text_preview", "body_lead", "mention_contexts", "target_mention_contexts",
    "markdown", "html", "raw_html", "rawhtml", "text", "content", "body", "full_text",
    "article_body", "article_text", "body_text",
})
SNIPPET_KEYS = frozenset({"snippet", "description", "summary"})
# Search engines' thumbnail caches are copies, not a hotlink to the publisher.
SEARCH_IMAGE_HOST_SUFFIXES = ("gstatic.com", "googleusercontent.com", "ggpht.com", "bing.net", "bing.com")
SEARCH_IMAGE_HOSTS = frozenset({"search.pstatic.net"})


def _key(value: object) -> str:
    return str(value).lower().replace("-", "_")


def original_image_url(value: object) -> bool:
    if not isinstance(value, str):
        return False
    try:
        parts = urlsplit(value.strip())
    except ValueError:
        return False
    host = (parts.hostname or "").lower()
    if parts.scheme not in ("http", "https") or not host:
        return False
    if host in SEARCH_IMAGE_HOSTS or (host.startswith("search") and host.endswith(".kakaocdn.net")):
        return False
    return not any(host == suffix or host.endswith("." + suffix) for suffix in SEARCH_IMAGE_HOST_SUFFIXES)


def _image_key(key: str) -> bool:
    return any(token in key for token in ("image", "thumb", "picture"))


def _scrub(value: object) -> object:
    if isinstance(value, Mapping):
        output = {}
        for key, child in value.items():
            name = _key(key)
            if name in BODY_KEYS:
                continue
            if name in SNIPPET_KEYS and isinstance(child, str):
                output[key] = child[:PUBLIC_SNIPPET_CHARS]
            elif _image_key(name) and isinstance(child, str):
                if original_image_url(child):
                    output[key] = child
            elif _image_key(name) and isinstance(child, list):
                output[key] = [url for url in child if original_image_url(url)]
            else:
                output[key] = _scrub(child)
        return output
    if isinstance(value, list):
        return [_scrub(child) for child in value]
    return value


def public_news_response(result: Mapping[str, object]) -> dict[str, object]:
    """Return a response copy without article bodies; the input is not changed."""
    output: dict[str, object] = {}
    for key, value in result.items():
        if key != "items" or not isinstance(value, list):
            output[key] = _scrub(deepcopy(value)) if key != "items" else deepcopy(value)
            continue
        items = []
        for item in value:
            public = _scrub(deepcopy(item))
            if isinstance(public, dict) and "thumb_urls" in public:
                thumbs = public.get("thumb_urls") or []
                public["primary_thumb_url"] = thumbs[0] if thumbs else None
            items.append(public)
        output[key] = items
    return output
