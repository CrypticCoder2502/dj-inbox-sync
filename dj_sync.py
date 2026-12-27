#!/usr/bin/env python3
"""Sync tagged DJ tracks from GitHub Gist or iCloud Drive into Apple Music and Rekordbox."""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

INBOX_FILENAME = "dj-inbox.json"
DEFAULT_ICLOUD_PATH = "~/Library/Mobile Documents/com~apple~CloudDocs/DJ-Inbox/dj-inbox.json"
DEFAULT_PAGE_URL = "https://crypticcoder2502.github.io/dj-inbox-sync/"
DEFAULT_ITUNES_COUNTRY = "in"
DEFAULT_NOT_FOUND_FILE = "youtube-not-found.md"
ODESLI_ENDPOINT = "https://api.song.link/v1-alpha.1/links"

_YOUTUBE_NOISE_RE = re.compile(
    r"[\(\[]\s*(?:official(?:\s+music|\s+lyric|\s+hd|\s+4k)?\s*(?:video|audio|visualizer|mv)|"
    r"lyric(?:s)?\s*video|audio\s*only|visualizer|full\s*(?:song|audio|video)|"
    r"4k\s*remaster|remastered(?:\s+\d{4})?|hd|hq|mv)\s*[\)\]]",
    re.IGNORECASE,
)
_STOP_WORDS = {"the", "a", "an", "and", "or", "of", "in", "on", "to", "for", "feat", "ft", "featuring", "x", "vs"}


def load_dotenv(env_path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not env_path.is_file():
        return values
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        values[key] = val
    return values


def get_setting(key: str, env_map: dict[str, str], default: str = "") -> str:
    return os.environ.get(key) or env_map.get(key) or default


class InboxStore:
    def load(self) -> list[dict[str, Any]]:
        raise NotImplementedError

    def save(self, items: list[dict[str, Any]]) -> None:
        raise NotImplementedError


class ICloudStore(InboxStore):
    def __init__(self, path: str) -> None:
        self.path = Path(path).expanduser()

    def load(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        text = self.path.read_text(encoding="utf-8").strip()
        if not text:
            return []
        data = json.loads(text)
        return data if isinstance(data, list) else []

    def save(self, items: list[dict[str, Any]]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(items, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        tmp.replace(self.path)


class GistStore(InboxStore):
    def __init__(self, gist_id: str, token: str) -> None:
        if not gist_id or not token:
            raise ValueError("GITHUB_GIST_ID and GITHUB_GIST_TOKEN are required for gist storage.")
        self.gist_id = gist_id
        self.token = token
        self.url = f"https://api.github.com/gists/{urllib.parse.quote(gist_id)}"

    def _headers(self) -> dict[str, str]:
        return {
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {self.token}",
            "User-Agent": "dj-inbox-sync",
        }

    def load(self) -> list[dict[str, Any]]:
        req = urllib.request.Request(self.url, headers=self._headers(), method="GET")
        with urllib.request.urlopen(req, timeout=15) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        files = payload.get("files") or {}
        entry = files.get(INBOX_FILENAME)
        if not entry or not (entry.get("content") or "").strip():
            return []
        data = json.loads(entry["content"])
        return data if isinstance(data, list) else []

    def save(self, items: list[dict[str, Any]]) -> None:
        body = json.dumps(
            {
                "files": {
                    INBOX_FILENAME: {
                        "content": json.dumps(items, indent=2, ensure_ascii=False) + "\n"
                    }
                }
            }
        ).encode("utf-8")
        headers = self._headers()
        headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.url, data=body, headers=headers, method="PATCH")
        with urllib.request.urlopen(req, timeout=15) as resp:
            resp.read()


def parse_odesli_response(data: dict[str, Any]) -> dict[str, str | None]:
    links = data.get("linksByPlatform") or {}
    apple_url = (links.get("appleMusic") or {}).get("url")
    beatport_url = (links.get("beatport") or {}).get("url")

    artist = None
    title = None
    entities = data.get("entitiesByUniqueId") or {}
    primary_id = data.get("entityUniqueId")
    primary = entities.get(primary_id) if primary_id else None
    if not primary and entities:
        primary = next(iter(entities.values()))
    if isinstance(primary, dict):
        artist = primary.get("artistName")
        title = primary.get("title")

    return {
        "appleMusicUrl": apple_url,
        "beatportUrl": beatport_url,
        "artist": artist,
        "title": title,
    }


def resolve_with_odesli(source_url: str, api_key: str = "", timeout: int = 10) -> dict[str, str | None]:
    params: dict[str, str] = {"url": source_url}
    if api_key:
        params["key"] = api_key
    query = urllib.parse.urlencode(params)
    req = urllib.request.Request(
        f"{ODESLI_ENDPOINT}?{query}",
        headers={"User-Agent": "dj-inbox-sync"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return parse_odesli_response(data)


def parse_apple_music_url(source_url: str, default_country: str = DEFAULT_ITUNES_COUNTRY) -> tuple[str | None, str]:
    parsed = urllib.parse.urlparse(source_url)
    qs = urllib.parse.parse_qs(parsed.query)
    segments = [s for s in parsed.path.split("/") if s]
    country = segments[0].lower() if segments and re.fullmatch(r"[a-z]{2}", segments[0], re.I) else default_country
    track_id = (qs.get("i") or [None])[0]
    if not track_id:
        for seg in reversed(segments):
            if seg.isdigit():
                track_id = seg
                break
    return track_id, country


def resolve_apple_music_url(
    source_url: str, default_country: str = DEFAULT_ITUNES_COUNTRY, timeout: int = 10
) -> dict[str, str | None]:
    track_id, country = parse_apple_music_url(source_url, default_country)
    if not track_id:
        return {}
    query = urllib.parse.urlencode({"id": track_id, "country": country})
    req = urllib.request.Request(
        f"https://itunes.apple.com/lookup?{query}",
        headers={"User-Agent": "dj-inbox-sync"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    results = data.get("results") or []
    if not results:
        return {}
    entry = results[0]
    return {
        "artist": entry.get("artistName"),
        "title": entry.get("trackName") or entry.get("collectionName"),
        "appleMusicUrl": entry.get("trackViewUrl") or source_url,
    }


def resolve_spotify_url(source_url: str, timeout: int = 10) -> dict[str, str | None]:
    req = urllib.request.Request(source_url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        page = resp.read().decode("utf-8", "ignore")
    m_title = re.search(r'<meta\s+property="og:title"\s+content="([^"]+)"', page)
    m_desc = re.search(r'<meta\s+property="og:description"\s+content="([^"]+)"', page)
    title = html.unescape(m_title.group(1)).strip() if m_title else None
    artist = None
    if m_desc:
        desc = html.unescape(m_desc.group(1)).strip()
        artist = desc.split("·", 1)[0].strip() or None
    return {"artist": artist, "title": title}


def _normalize_tokens(text: str) -> set[str]:
    words = re.findall(r"[a-z0-9]+", (text or "").lower())
    return {w for w in words if len(w) > 1 and w not in _STOP_WORDS}


def is_track_match(query_artist: str, query_title: str, cand_artist: str, cand_title: str) -> bool:
    q_title = _normalize_tokens(query_title)
    c_title = _normalize_tokens(cand_title)
    if not q_title or not c_title:
        return False
    title_overlap = len(q_title & c_title) / len(q_title)
    if title_overlap < 0.5:
        return False
    q_artist = _normalize_tokens(query_artist)
    if not q_artist:
        return True
    c_combined = _normalize_tokens(f"{cand_artist} {cand_title}")
    return bool(q_artist & c_combined)


def parse_youtube_title(raw_title: str, author_name: str = "") -> tuple[str, str]:
    cleaned = html.unescape(raw_title or "").strip()
    cleaned = _YOUTUBE_NOISE_RE.sub("", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" -–—|")

    primary = cleaned.split("|", 1)[0].strip() if "|" in cleaned else cleaned
    for sep in (" - ", " – ", " — "):
        if sep in primary:
            left, right = primary.split(sep, 1)
            if left.strip() and right.strip():
                return left.strip(), right.strip()

    author = re.sub(r"\s*-\s*Topic$", "", (author_name or "").strip(), flags=re.IGNORECASE)
    author = re.sub(r"VEVO$", "", author, flags=re.IGNORECASE).strip()
    return author, primary


def resolve_youtube_url(source_url: str, timeout: int = 10) -> dict[str, str | None]:
    query = urllib.parse.urlencode({"url": source_url, "format": "json"})
    req = urllib.request.Request(
        f"https://www.youtube.com/oembed?{query}",
        headers={"User-Agent": "dj-inbox-sync"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    artist, title = parse_youtube_title(data.get("title") or "", data.get("author_name") or "")
    return {"artist": artist or None, "title": title or None}


def search_beatport_track(artist: str, title: str, timeout: int = 10) -> str | None:
    terms = []
    if artist.strip():
        terms.append(f'"{artist.strip()}"')
    if title.strip():
        terms.append(f'"{title.strip()}"')
    if not terms:
        return None
    query = urllib.parse.urlencode({"q": f"site:beatport.com/track {' '.join(terms)}"})
    req = urllib.request.Request(
        "https://lite.duckduckgo.com/lite/",
        data=query.encode("utf-8"),
        headers={
            "User-Agent": "Mozilla/5.0",
            "Content-Type": "application/x-www-form-urlencoded",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        body = urllib.parse.unquote(resp.read().decode("utf-8", "ignore"))
    matches = list(dict.fromkeys(re.findall(r"https?://(?:www\.)?beatport\.com/track/([a-zA-Z0-9_-]+)/(\d+)", body)))
    q_title = _normalize_tokens(title)
    for slug, track_id in matches:
        slug_tokens = _normalize_tokens(slug.replace("-", " "))
        if not q_title or (len(q_title & slug_tokens) / len(q_title)) >= 0.5:
            return f"https://www.beatport.com/track/{slug}/{track_id}"
    return None


def search_itunes_track(
    artist: str, title: str, country: str = DEFAULT_ITUNES_COUNTRY, timeout: int = 10, require_match: bool = False
) -> dict[str, str | None]:
    term = f"{artist} {title}".strip()
    if not term:
        return {}
    query = urllib.parse.urlencode({"term": term, "entity": "song", "country": country, "limit": 5})
    req = urllib.request.Request(
        f"https://itunes.apple.com/search?{query}",
        headers={"User-Agent": "dj-inbox-sync"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    results = data.get("results") or []
    for entry in results:
        cand_artist = entry.get("artistName") or ""
        cand_title = entry.get("trackName") or ""
        if not require_match or is_track_match(artist, title, cand_artist, cand_title):
            return {
                "artist": cand_artist or None,
                "title": cand_title or None,
                "appleMusicUrl": entry.get("trackViewUrl"),
            }
    return {}


def is_youtube_source(source_url: str, source_app: str = "") -> bool:
    low = (source_url or "").lower()
    return (source_app or "").lower() == "youtube" or "youtube.com" in low or "youtu.be" in low


def resolve_track_metadata(
    source_url: str,
    artist: str = "",
    title: str = "",
    country: str = DEFAULT_ITUNES_COUNTRY,
    odesli_api_key: str = "",
    source_app: str = "",
) -> dict[str, Any]:
    info: dict[str, Any] = {}
    low = source_url.lower()
    if is_youtube_source(source_url, source_app):
        if source_url and (not artist or not title):
            yt = resolve_youtube_url(source_url)
            artist = artist or (yt.get("artist") or "")
            title = title or (yt.get("title") or "")
            if yt.get("artist"):
                info["artist"] = yt["artist"]
            if yt.get("title"):
                info["title"] = yt["title"]
        bp_url = search_beatport_track(artist, title) if (artist or title) else None
        if bp_url:
            info["beatportUrl"] = bp_url
            info["matchedPlatform"] = "beatport"
            info["notFound"] = False
            return info
        am = search_itunes_track(artist, title, country=country, require_match=True) if (artist or title) else {}
        if am.get("appleMusicUrl"):
            info["appleMusicUrl"] = am["appleMusicUrl"]
            if not info.get("artist") and am.get("artist"):
                info["artist"] = am["artist"]
            if not info.get("title") and am.get("title"):
                info["title"] = am["title"]
            info["matchedPlatform"] = "apple_music"
            info["notFound"] = False
            return info
        info["matchedPlatform"] = "not_found"
        info["notFound"] = True
        return info

    if "music.apple.com" in low:
        info.update(resolve_apple_music_url(source_url, default_country=country))
        if info.get("appleMusicUrl"):
            info["matchedPlatform"] = "apple_music"
    elif "spotify.com" in low:
        info.update(resolve_spotify_url(source_url))
        found_artist = info.get("artist") or artist
        found_title = info.get("title") or title
        if found_artist or found_title:
            am = search_itunes_track(found_artist, found_title, country=country, require_match=True)
            if am.get("appleMusicUrl"):
                info["appleMusicUrl"] = am["appleMusicUrl"]
                info["matchedPlatform"] = "apple_music"
    elif odesli_api_key and source_url:
        info.update(resolve_with_odesli(source_url, api_key=odesli_api_key))
    elif artist or title:
        info.update(search_itunes_track(artist, title, country=country, require_match=True))
    return info


def enrich_item(
    item: dict[str, Any],
    fetch_remote: bool = True,
    country: str = DEFAULT_ITUNES_COUNTRY,
    odesli_api_key: str = "",
) -> bool:
    """Resolve missing streaming URLs and metadata. Returns True if item changed."""
    changed = False
    resolved = item.setdefault("resolved", {})
    source_url = (item.get("sourceUrl") or "").strip()
    source_app = (item.get("sourceApp") or "").strip()
    youtube = is_youtube_source(source_url, source_app)

    if source_url and "music.apple.com" in source_url and not resolved.get("appleMusicUrl"):
        resolved["appleMusicUrl"] = source_url
        changed = True
    if source_url and "beatport.com" in source_url and not resolved.get("beatportUrl"):
        resolved["beatportUrl"] = source_url
        changed = True

    if youtube:
        needs_lookup = bool(
            fetch_remote
            and (source_url or item.get("artist") or item.get("title"))
            and not resolved.get("beatportUrl")
            and not resolved.get("appleMusicUrl")
            and not resolved.get("notFound")
        )
    else:
        needs_lookup = bool(
            fetch_remote
            and (source_url or item.get("artist") or item.get("title"))
            and (not resolved.get("appleMusicUrl") or not item.get("artist") or not item.get("title"))
        )

    if needs_lookup:
        try:
            info = resolve_track_metadata(
                source_url,
                artist=item.get("artist") or "",
                title=item.get("title") or "",
                country=country,
                odesli_api_key=odesli_api_key,
                source_app=source_app,
            )
            if info.get("appleMusicUrl") and not resolved.get("appleMusicUrl"):
                resolved["appleMusicUrl"] = info["appleMusicUrl"]
                changed = True
            if info.get("beatportUrl") and not resolved.get("beatportUrl"):
                resolved["beatportUrl"] = info["beatportUrl"]
                changed = True
            if info.get("matchedPlatform") and resolved.get("matchedPlatform") != info["matchedPlatform"]:
                resolved["matchedPlatform"] = info["matchedPlatform"]
                changed = True
            if "notFound" in info and resolved.get("notFound") != info["notFound"]:
                resolved["notFound"] = info["notFound"]
                changed = True
            if info.get("artist") and not item.get("artist"):
                item["artist"] = info["artist"]
                changed = True
            if info.get("title") and not item.get("title"):
                item["title"] = info["title"]
                changed = True
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            print(f"  [warn] Metadata lookup skipped for {source_url or item.get('title')}: {exc}", file=sys.stderr)

    return changed


def build_search_urls(item: dict[str, Any]) -> tuple[str, str]:
    query = urllib.parse.quote(f"{item.get('artist') or ''} {item.get('title') or ''}".strip())
    resolved = item.get("resolved") or {}
    apple = resolved.get("appleMusicUrl") or (
        f"https://music.apple.com/search?term={query}" if query else ""
    )
    beatport = resolved.get("beatportUrl") or (
        f"https://www.beatport.com/search?q={query}" if query else ""
    )
    return apple, beatport


def format_tags(tags: dict[str, Any]) -> str:
    parts: list[str] = []
    rating = tags.get("rating")
    if rating:
        parts.append(f"{rating}★")
    for key, label in [
        ("vibe", "Vibe"),
        ("situation", "Situation"),
        ("components", "Components"),
        ("extraPhase", "Extra Phase"),
        ("manualPlaylists", "Playlist"),
    ]:
        vals = tags.get(key) or []
        if vals:
            parts.append(f"{label}: {', '.join(vals)}")
    return " | ".join(parts) if parts else "(no tags)"


def is_youtube_not_found(item: dict[str, Any]) -> bool:
    resolved = item.get("resolved") or {}
    return bool(
        is_youtube_source(item.get("sourceUrl") or "", item.get("sourceApp") or "")
        and (resolved.get("notFound") or (not resolved.get("beatportUrl") and not resolved.get("appleMusicUrl")))
    )


def render_youtube_not_found(items: list[dict[str, Any]]) -> str:
    missing = [x for x in items if is_youtube_not_found(x)]
    lines = ["# YouTube Songs Not Found (Beatport & Apple Music)", ""]
    if not missing:
        lines.append("No missing YouTube tracks.")
        return "\n".join(lines) + "\n"
    for idx, item in enumerate(missing, 1):
        artist = item.get("artist") or "Unknown Artist"
        title = item.get("title") or "Untitled"
        tag_str = format_tags(item.get("tags") or {})
        lines.append(f"## {idx}. {artist} — {title}")
        lines.append(f"- **ID:** `{item.get('id', '')}`")
        lines.append(f"- **Tags:** {tag_str}")
        if item.get("sourceUrl"):
            lines.append(f"- **YouTube:** {item['sourceUrl']}")
        if item.get("notes"):
            lines.append(f"- **Note:** {item['notes']}")
        lines.append("")
    return "\n".join(lines)


def render_checklist(items: list[dict[str, Any]]) -> str:
    lines = ["# DJ Inbox Pending Checklist", ""]
    if not items:
        lines.append("No pending tracks.")
        return "\n".join(lines) + "\n"

    found_items = [x for x in items if not is_youtube_not_found(x)]
    missing_yt = [x for x in items if is_youtube_not_found(x)]

    for idx, item in enumerate(found_items, 1):
        artist = item.get("artist") or "Unknown Artist"
        title = item.get("title") or "Untitled"
        resolved = item.get("resolved") or {}
        platform = resolved.get("matchedPlatform")
        badge = f" [{platform.replace('_', ' ').title()}]" if platform in ("beatport", "apple_music") else ""
        apple_url, beatport_url = build_search_urls(item)
        tag_str = format_tags(item.get("tags") or {})
        lines.append(f"## {idx}. {artist} — {title}{badge}")
        lines.append(f"- **ID:** `{item.get('id', '')}`")
        lines.append(f"- **Tags:** {tag_str}")
        if item.get("notes"):
            lines.append(f"- **Note:** {item['notes']}")
        if platform == "beatport" and resolved.get("beatportUrl"):
            lines.append(f"- **Beatport:** {resolved['beatportUrl']}")
        else:
            if apple_url:
                lines.append(f"- **Apple Music:** {apple_url}")
            if beatport_url:
                lines.append(f"- **Beatport:** {beatport_url}")
        if item.get("sourceUrl") and is_youtube_source(item["sourceUrl"], item.get("sourceApp") or ""):
            lines.append(f"- **YouTube:** {item['sourceUrl']}")
        lines.append("")

    if missing_yt:
        lines.append("## YouTube Songs Not Found (Beatport & Apple Music)")
        lines.append("")
        for idx, item in enumerate(missing_yt, 1):
            artist = item.get("artist") or "Unknown Artist"
            title = item.get("title") or "Untitled"
            tag_str = format_tags(item.get("tags") or {})
            lines.append(f"### {idx}. {artist} — {title}")
            lines.append(f"- **ID:** `{item.get('id', '')}`")
            lines.append(f"- **Tags:** {tag_str}")
            if item.get("sourceUrl"):
                lines.append(f"- **YouTube:** {item['sourceUrl']}")
            if item.get("notes"):
                lines.append(f"- **Note:** {item['notes']}")
            lines.append("")

    return "\n".join(lines)


def open_in_apple_music(apple_url: str) -> None:
    if not apple_url:
        return
    music_scheme = apple_url.replace("https://music.apple.com", "music://music.apple.com", 1)
    subprocess.run(["open", music_scheme], check=False)


def ensure_apple_music_playlist(playlist_name: str) -> bool:
    escaped = playlist_name.replace('"', '\\"')
    script = f'''
tell application "Music"
    if not (exists user playlist "{escaped}") then
        make new user playlist with properties {{name:"{escaped}"}}
    end if
end tell
'''
    res = subprocess.run(["osascript", "-e", script], capture_output=True, text=True)
    return res.returncode == 0


def build_store(env_map: dict[str, str], storage_override: str | None) -> InboxStore:
    mode = (storage_override or get_setting("DJ_INBOX_STORAGE", env_map, "gist")).strip().lower()
    if mode == "icloud":
        path = get_setting("ICLOUD_INBOX_PATH", env_map, DEFAULT_ICLOUD_PATH)
        return ICloudStore(path)
    if mode == "gist":
        return GistStore(
            get_setting("GITHUB_GIST_ID", env_map),
            get_setting("GITHUB_GIST_TOKEN", env_map),
        )
    raise ValueError(f"Unsupported DJ_INBOX_STORAGE value: {mode}")


def mark_items_synced(items: list[dict[str, Any]], target_ids: set[str] | None) -> int:
    now = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    count = 0
    for item in items:
        if item.get("status") != "pending":
            continue
        if target_ids is None or item.get("id") in target_ids:
            item["status"] = "synced"
            item["syncedAt"] = now
            count += 1
    return count


def build_setup_url(page_url: str, gist_id: str, token: str) -> str:
    gid = gist_id.strip()
    tok = token.strip()
    if not gid or not tok:
        raise ValueError("GITHUB_GIST_ID and GITHUB_GIST_TOKEN are required in .env.")
    base = page_url.strip().split("#", 1)[0].split("?", 1)[0]
    query = urllib.parse.urlencode({"g": gid, "t": tok})
    return f"{base}#setup={query}"


def show_setup_qr(env_map: dict[str, str]) -> int:
    page_url = get_setting("DJ_INBOX_PAGE_URL", env_map, DEFAULT_PAGE_URL)
    gist_id = get_setting("GITHUB_GIST_ID", env_map)
    token = get_setting("GITHUB_GIST_TOKEN", env_map)
    setup_url = build_setup_url(page_url, gist_id, token)

    swift_code = r"""
import Foundation
import CoreImage
import AppKit

let outPath = CommandLine.arguments[1]
let inputData = FileHandle.standardInput.readDataToEndOfFile()
guard let raw = String(data: inputData, encoding: .utf8)?.trimmingCharacters(in: .whitespacesAndNewlines),
      let data = raw.data(using: .utf8),
      let filter = CIFilter(name: "CIQRCodeGenerator") else {
    fputs("Failed to initialize QR filter.\n", stderr)
    exit(1)
}
filter.setValue(data, forKey: "inputMessage")
filter.setValue("M", forKey: "inputCorrectionLevel")
guard let output = filter.outputImage else { exit(1) }

let scaled = output.transformed(by: CGAffineTransform(scaleX: 12.0, y: 12.0))
let pad: CGFloat = 48.0
let extent = scaled.extent
let totalSize = CGSize(width: extent.width + pad * 2, height: extent.height + pad * 2)

let rep = NSBitmapImageRep(
    bitmapDataPlanes: nil,
    pixelsWide: Int(totalSize.width),
    pixelsHigh: Int(totalSize.height),
    bitsPerSample: 8,
    samplesPerPixel: 4,
    hasAlpha: true,
    isPlanar: false,
    colorSpaceName: .deviceRGB,
    bytesPerRow: 0,
    bitsPerPixel: 0
)!
NSGraphicsContext.saveGraphicsState()
NSGraphicsContext.current = NSGraphicsContext(bitmapImageRep: rep)
NSColor.white.setFill()
NSRect(origin: .zero, size: totalSize).fill()
let ciCtx = CIContext(cgContext: NSGraphicsContext.current!.cgContext, options: nil)
ciCtx.draw(scaled, in: CGRect(x: pad, y: pad, width: extent.width, height: extent.height), from: extent)
NSGraphicsContext.restoreGraphicsState()

guard let png = rep.representation(using: .png, properties: [:]) else { exit(1) }
try png.write(to: URL(fileURLWithPath: outPath))
"""
    with tempfile.TemporaryDirectory(prefix="dj-inbox-qr-") as tmp:
        qr_path = Path(tmp) / "setup-qr.png"
        res = subprocess.run(
            ["swift", "-", str(qr_path)],
            input=setup_url,
            text=True,
            capture_output=True,
        )
        if res.returncode != 0:
            raise RuntimeError(f"QR generation failed: {res.stderr.strip()}")
        subprocess.run(["open", str(qr_path)], check=False)
        print("QR code opened in Preview. Scan it with your iPhone Camera and tap the Safari link.")
        try:
            input("Press Enter after iPhone Safari shows Connected to delete the temporary QR image...")
        except EOFError:
            pass
    print("Temporary QR image deleted.")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Sync DJ inbox tracks from iPhone to Mac.")
    parser.add_argument("--storage", choices=["gist", "icloud"], help="Override DJ_INBOX_STORAGE.")
    parser.add_argument("--no-resolve", action="store_true", help="Skip remote metadata/store lookups.")
    parser.add_argument("--dry-run", action="store_true", help="Print pending tracks without writing changes.")
    parser.add_argument("--open-apple-music", action="store_true", help="Open resolved Apple Music links in Music.app.")
    parser.add_argument("--open-matches", action="store_true", help="Open Beatport matches in browser and Apple Music matches in Music.app.")
    parser.add_argument("--export-checklist", metavar="FILE", help="Write pending tracks to a Markdown checklist.")
    parser.add_argument("--not-found-file", metavar="FILE", help="Path for YouTube songs not found on Beatport or Apple Music.")
    parser.add_argument("--mark-synced", nargs="+", metavar="ID", help="Mark one or more item IDs as synced (or ALL).")
    parser.add_argument("--show-qr", action="store_true", help="Open a temporary local QR code to pair iPhone Safari.")
    args = parser.parse_args(argv)

    repo_dir = Path(__file__).resolve().parent
    env_map = load_dotenv(repo_dir / ".env")
    if args.show_qr:
        return show_setup_qr(env_map)

    store = build_store(env_map, args.storage)
    items = store.load()

    if args.mark_synced:
        targets = None if "ALL" in [x.upper() for x in args.mark_synced] else set(args.mark_synced)
        updated = mark_items_synced(items, targets)
        if not args.dry_run and updated > 0:
            store.save(items)
        print(f"Marked {updated} item(s) as synced.")
        return 0

    pending = [x for x in items if x.get("status") == "pending"]
    country = get_setting("ITUNES_COUNTRY", env_map, DEFAULT_ITUNES_COUNTRY)
    odesli_api_key = get_setting("ODESLI_API_KEY", env_map, "")
    any_changed = False
    for item in pending:
        if enrich_item(item, fetch_remote=not args.no_resolve, country=country, odesli_api_key=odesli_api_key):
            any_changed = True

    if any_changed and not args.dry_run:
        store.save(items)

    checklist = render_checklist(pending)
    print(checklist)

    missing_yt = [x for x in pending if is_youtube_not_found(x)]
    if missing_yt and not args.dry_run:
        not_found_path = Path(args.not_found_file) if args.not_found_file else (repo_dir / DEFAULT_NOT_FOUND_FILE)
        not_found_path.write_text(render_youtube_not_found(pending), encoding="utf-8")
        print(f"Wrote {len(missing_yt)} unfound YouTube track(s) to {not_found_path}")

    if args.export_checklist:
        Path(args.export_checklist).write_text(checklist, encoding="utf-8")
        print(f"Wrote checklist to {args.export_checklist}")

    if (args.open_apple_music or args.open_matches) and pending:
        playlist_name = get_setting("APPLE_MUSIC_PLAYLIST", env_map, "00 DJ Inbox")
        opened_music = False
        for item in pending:
            if is_youtube_not_found(item):
                continue
            resolved = item.get("resolved") or {}
            if args.open_matches and resolved.get("matchedPlatform") == "beatport" and resolved.get("beatportUrl"):
                subprocess.run(["open", resolved["beatportUrl"]], check=False)
                continue
            apple_url = resolved.get("appleMusicUrl") or (build_search_urls(item)[0] if not is_youtube_source(item.get("sourceUrl") or "", item.get("sourceApp") or "") else "")
            if apple_url:
                if not opened_music:
                    ensure_apple_music_playlist(playlist_name)
                    opened_music = True
                open_in_apple_music(apple_url)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
