"""Maps a page URL to the organisation that owns it."""
from __future__ import annotations

from urllib.parse import unquote, urlsplit


def org_for(url, cfg):
    _, path = cfg.split_language(unquote(urlsplit(url).path))
    orgs = cfg.data["orgs"]
    overrides = orgs.get("overrides") or {}
    for prefix in sorted(overrides, key=len, reverse=True):
        if path == prefix.rstrip("/") or path.startswith(prefix.rstrip("/") + "/"):
            return overrides[prefix]
    for pattern in cfg.org_patterns:
        match = pattern.search(path)
        if match:
            slug = match.group(1)
            return (orgs.get("names") or {}).get(slug) or slug.replace("-", " ").capitalize()
    return orgs["default"]
