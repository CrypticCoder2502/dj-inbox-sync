#!/usr/bin/env python3
"""Sync tagged DJ tracks from GitHub Gist or iCloud Drive into Apple Music and Rekordbox."""

from __future__ import annotations

import argparse
import getpass
import html
import http.cookiejar
import json
import os
import re
import subprocess
import sys
import tempfile
import time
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
DEFAULT_NOT_FOUND_FILE = "not-found.md"
DEFAULT_BEATPORT_TOKEN_FILE = ".beatport-token.json"
BEATPORT_API_BASE = "https://api.beatport.com/v4"
BEATPORT_REDIRECT_URI = "https://api.beatport.com/v4/auth/o/post-message/"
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

    def save(self, items: list[dict[str, Any]], not_found_md: str | None = None) -> None:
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

    def save(self, items: list[dict[str, Any]], not_found_md: str | None = None) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(items, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        tmp.replace(self.path)
        if not_found_md is not None:
            nf_path = self.path.parent / DEFAULT_NOT_FOUND_FILE
            nf_path.write_text(not_found_md, encoding="utf-8")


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

    def save(self, items: list[dict[str, Any]], not_found_md: str | None = None) -> None:
        files_payload: dict[str, dict[str, str]] = {
            INBOX_FILENAME: {
                "content": json.dumps(items, indent=2, ensure_ascii=False) + "\n"
            }
        }
        if not_found_md is not None:
            files_payload[DEFAULT_NOT_FOUND_FILE] = {"content": not_found_md}
        body = json.dumps({"files": files_payload}).encode("utf-8")
        headers = self._headers()
        headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.url, data=body, headers=headers, method="PATCH")
        with urllib.request.urlopen(req, timeout=15) as resp:
            resp.read()

    def save_not_found(self, not_found_md: str) -> None:
        body = json.dumps(
            {"files": {DEFAULT_NOT_FOUND_FILE: {"content": not_found_md}}}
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


_PAREN_GROUP_RE = re.compile(r"\s*[\(\[][^\)\]]*[\)\]]")
_FEAT_TAIL_RE = re.compile(r"\s+(?:feat\.?|ft\.?|featuring)\b.*$", re.IGNORECASE)


def _strip_title_qualifiers(title: str) -> str:
    cleaned = _PAREN_GROUP_RE.sub(" ", title or "")
    cleaned = _FEAT_TAIL_RE.sub("", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


def is_track_match(query_artist: str, query_title: str, cand_artist: str, cand_title: str) -> bool:
    q_title = _normalize_tokens(query_title)
    c_title = _normalize_tokens(cand_title)
    if not q_title or not c_title:
        return False
    q_core = _normalize_tokens(_strip_title_qualifiers(query_title))
    c_core = _normalize_tokens(_strip_title_qualifiers(cand_title))
    if q_core:
        target = c_core or c_title
        title_overlap = len(q_core & target) / len(q_core)
    else:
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


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def fetch_beatport_client_id(timeout: int = 15) -> str:
    req = urllib.request.Request(f"{BEATPORT_API_BASE}/docs/", headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        docs_html = resp.read().decode("utf-8", "ignore")
    for src in re.findall(r'src="([^"]+\.js[^"]*)"', docs_html):
        js_url = src if src.startswith("http") else f"https://api.beatport.com{src}"
        js_req = urllib.request.Request(js_url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(js_req, timeout=timeout) as js_resp:
            js_text = js_resp.read().decode("utf-8", "ignore")
        match = re.search(r'API_CLIENT_ID\s*[:=]\s*["\']([^"\']+)["\']', js_text)
        if match:
            return match.group(1)
    raise RuntimeError("Could not locate Beatport docs API_CLIENT_ID.")


def _extract_remix_qualifiers(title: str) -> set[str]:
    """Extract distinctive remixer/version tokens inside parentheses/brackets when a remix is requested."""
    remix_markers = {"remix", "edit", "vip", "dub", "bootleg", "rework"}
    stop = remix_markers | {"extended", "original", "radio", "club", "mix", "version", "feat", "ft", "the", "a", "an"}
    qualifiers: set[str] = set()
    for group in re.findall(r"[\(\[]([^\)\]]+)[\)\]]", title or ""):
        tokens = _normalize_tokens(group)
        if tokens & remix_markers:
            qualifiers |= (tokens - stop)
    return qualifiers


def pick_best_beatport_track(
    artist: str, title: str, candidates: list[dict[str, Any]]
) -> dict[str, Any] | None:
    req_tokens = _normalize_tokens(title)
    remix_markers = {"remix", "edit", "vip", "dub", "bootleg", "rework"}
    wants_remix = bool(req_tokens & remix_markers)
    remix_qualifiers = _extract_remix_qualifiers(title) if wants_remix else set()

    best: tuple[float, dict[str, Any]] | None = None
    for cand in candidates:
        if cand.get("is_available_for_streaming") is False:
            continue
        tid = cand.get("id")
        slug = cand.get("slug") or ""
        name = (cand.get("name") or "").strip()
        mix_name = (cand.get("mix_name") or "").strip()
        artists = [a.get("name", "").strip() for a in (cand.get("artists") or []) if isinstance(a, dict) and a.get("name")]
        remixers = [a.get("name", "").strip() for a in (cand.get("remixers") or []) if isinstance(a, dict) and a.get("name")]
        artist_str = ", ".join(artists)
        all_artists = " ".join(artists + remixers)
        combined_title = f"{name} ({mix_name})" if mix_name else name

        if not tid or not is_track_match(artist, title, all_artists, combined_title):
            continue

        if remix_qualifiers:
            cand_remix_tokens = _normalize_tokens(mix_name) | _normalize_tokens(" ".join(remixers))
            if not (remix_qualifiers & cand_remix_tokens):
                continue

        score = 0.0
        mix_low = mix_name.lower()
        cand_tokens = _normalize_tokens(combined_title)
        if req_tokens:
            score += 2.0 * (len(req_tokens & cand_tokens) / len(req_tokens))
        if wants_remix:
            if _normalize_tokens(mix_name) & req_tokens:
                score += 4.0
        else:
            if "extended" in mix_low:
                score += 3.0
            elif "original" in mix_low or "club" in mix_low:
                score += 2.0
            elif "radio" in mix_low:
                score -= 1.0
            if any(bad in mix_low for bad in ("acapella", "instrumental")):
                score -= 2.0

        info = {
            "beatportTrackId": int(tid),
            "beatportUrl": f"https://www.beatport.com/track/{slug or 'track'}/{tid}",
            "beatportMixName": mix_name or None,
            "artist": artist_str or None,
            "title": combined_title if (mix_name and mix_name.lower() not in name.lower()) else name,
        }
        if best is None or score > best[0]:
            best = (score, info)

    return best[1] if best else None


class BeatportClient:
    def __init__(self, token_path: Path, token_data: dict[str, Any] | None = None):
        self.token_path = token_path
        self.token_data = token_data or self._load_token()

    def _load_token(self) -> dict[str, Any]:
        if not self.token_path.is_file():
            return {}
        try:
            return json.loads(self.token_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}

    def _save_token(self, data: dict[str, Any]) -> None:
        self.token_data = data
        self.token_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        try:
            os.chmod(self.token_path, 0o600)
        except OSError:
            pass

    @property
    def is_configured(self) -> bool:
        return bool(self.token_data.get("access_token") or self.token_data.get("refresh_token"))

    def login(self, username: str, password: str, timeout: int = 15) -> dict[str, Any]:
        client_id = fetch_beatport_client_id(timeout=timeout)
        jar = http.cookiejar.CookieJar()
        opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(jar),
            _NoRedirectHandler(),
        )
        login_req = urllib.request.Request(
            f"{BEATPORT_API_BASE}/auth/login/",
            data=json.dumps({"username": username, "password": password}).encode("utf-8"),
            headers={"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"},
            method="POST",
        )
        with opener.open(login_req, timeout=timeout) as resp:
            if resp.status >= 400:
                raise RuntimeError(f"Beatport login failed (HTTP {resp.status}).")

        auth_query = urllib.parse.urlencode(
            {
                "response_type": "code",
                "client_id": client_id,
                "redirect_uri": BEATPORT_REDIRECT_URI,
            }
        )
        auth_req = urllib.request.Request(
            f"{BEATPORT_API_BASE}/auth/o/authorize/?{auth_query}",
            headers={"User-Agent": "Mozilla/5.0"},
        )
        location = ""
        try:
            with opener.open(auth_req, timeout=timeout) as resp:
                location = resp.headers.get("Location") or ""
        except urllib.error.HTTPError as exc:
            if exc.code in (301, 302, 303, 307, 308):
                location = exc.headers.get("Location") or ""
            else:
                raise RuntimeError(f"Beatport OAuth authorize failed (HTTP {exc.code}).") from exc

        code = (urllib.parse.parse_qs(urllib.parse.urlparse(location).query).get("code") or [None])[0]
        if not code:
            raise RuntimeError("Beatport login did not return an OAuth authorization code. Check credentials.")

        token_body = urllib.parse.urlencode(
            {
                "code": code,
                "grant_type": "authorization_code",
                "redirect_uri": BEATPORT_REDIRECT_URI,
                "client_id": client_id,
            }
        ).encode("utf-8")
        token_req = urllib.request.Request(
            f"{BEATPORT_API_BASE}/auth/o/token/",
            data=token_body,
            headers={"Content-Type": "application/x-www-form-urlencoded", "User-Agent": "Mozilla/5.0"},
            method="POST",
        )
        with urllib.request.urlopen(token_req, timeout=timeout) as resp:
            tok = json.loads(resp.read().decode("utf-8"))

        saved = {
            "access_token": tok["access_token"],
            "refresh_token": tok.get("refresh_token", ""),
            "expires_at": int(time.time()) + int(tok.get("expires_in", 36000)) - 120,
            "client_id": client_id,
        }
        self._save_token(saved)
        return saved

    def refresh(self, timeout: int = 15) -> str:
        rt = self.token_data.get("refresh_token")
        cid = self.token_data.get("client_id") or fetch_beatport_client_id(timeout=timeout)
        if not rt:
            raise RuntimeError("Beatport token expired and no refresh_token is saved. Run dj-sync --beatport-login.")
        body = urllib.parse.urlencode(
            {
                "grant_type": "refresh_token",
                "refresh_token": rt,
                "client_id": cid,
            }
        ).encode("utf-8")
        req = urllib.request.Request(
            f"{BEATPORT_API_BASE}/auth/o/token/",
            data=body,
            headers={"Content-Type": "application/x-www-form-urlencoded", "User-Agent": "Mozilla/5.0"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            tok = json.loads(resp.read().decode("utf-8"))
        saved = {
            "access_token": tok["access_token"],
            "refresh_token": tok.get("refresh_token") or rt,
            "expires_at": int(time.time()) + int(tok.get("expires_in", 36000)) - 120,
            "client_id": cid,
        }
        self._save_token(saved)
        return saved["access_token"]

    def _access_token(self) -> str:
        if not self.is_configured:
            raise RuntimeError("Beatport is not logged in. Run dj-sync --beatport-login.")
        if int(time.time()) >= int(self.token_data.get("expires_at", 0)) and self.token_data.get("refresh_token"):
            return self.refresh()
        return self.token_data["access_token"]

    def _request_json(
        self, method: str, path: str, payload: dict[str, Any] | None = None, timeout: int = 15
    ) -> dict[str, Any]:
        url = path if path.startswith("http") else f"{BEATPORT_API_BASE}{path}"
        for attempt in range(2):
            headers = {
                "Authorization": f"Bearer {self._access_token()}",
                "Accept": "application/json",
                "User-Agent": "dj-inbox-sync",
            }
            data = None
            if payload is not None:
                data = json.dumps(payload).encode("utf-8")
                headers["Content-Type"] = "application/json"
            req = urllib.request.Request(url, data=data, headers=headers, method=method)
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    raw = resp.read().decode("utf-8")
                    return json.loads(raw) if raw.strip() else {}
            except urllib.error.HTTPError as exc:
                if exc.code == 401 and attempt == 0 and self.token_data.get("refresh_token"):
                    self.refresh(timeout=timeout)
                    continue
                raise
        return {}

    def search_track(self, artist: str, title: str) -> dict[str, Any] | None:
        clean_artist = re.sub(r"\s+", " ", (artist or "")).strip()
        clean_title = re.sub(r"\s+", " ", (title or "")).strip()
        q = f"{clean_artist} {clean_title}".strip()
        if not q:
            return None
        query = urllib.parse.urlencode({"q": q, "type": "tracks", "per_page": 10})
        data = self._request_json("GET", f"/catalog/search/?{query}")
        tracks = data.get("tracks") or []
        return pick_best_beatport_track(clean_artist, clean_title, tracks)

    def ensure_playlist(self, playlist_name: str) -> int:
        data = self._request_json("GET", "/my/playlists/?per_page=100")
        for pl in data.get("results") or []:
            if (pl.get("name") or "").strip() == playlist_name:
                return int(pl["id"])
        created = self._request_json("POST", "/my/playlists/", {"name": playlist_name})
        return int(created["id"])

    def get_playlist_track_ids(self, playlist_id: int) -> set[int]:
        ids: set[int] = set()
        next_url: str | None = f"/my/playlists/{playlist_id}/tracks/?per_page=100"
        while next_url:
            data = self._request_json("GET", next_url)
            for row in data.get("results") or []:
                track_obj = row.get("track") if isinstance(row.get("track"), dict) else row
                tid = track_obj.get("id") if isinstance(track_obj, dict) else None
                if tid is not None:
                    ids.add(int(tid))
            next_url = data.get("next")
        return ids

    def sync_playlist(self, playlist_name: str, track_ids: list[int]) -> tuple[int, int, int]:
        pid = self.ensure_playlist(playlist_name)
        existing = self.get_playlist_track_ids(pid)
        to_add = [tid for tid in dict.fromkeys(track_ids) if tid not in existing]
        if to_add:
            self._request_json("POST", f"/my/playlists/{pid}/tracks/bulk/", {"track_ids": to_add})
        return pid, len(to_add), len(existing)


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
    beatport_client: BeatportClient | None = None,
    existing_apple_url: str = "",
) -> dict[str, Any]:
    """Resolve metadata, then match Beatport first, Apple Music second, else Not Found."""
    info: dict[str, Any] = {}
    low = (source_url or "").lower()

    # 1. Extract artist/title from source URL if missing
    if is_youtube_source(source_url, source_app):
        if source_url and (not artist or not title):
            yt = resolve_youtube_url(source_url)
            artist = artist or (yt.get("artist") or "")
            title = title or (yt.get("title") or "")
            if yt.get("artist"):
                info["artist"] = yt["artist"]
            if yt.get("title"):
                info["title"] = yt["title"]
    elif "music.apple.com" in low:
        if not artist or not title or not existing_apple_url:
            am_meta = resolve_apple_music_url(source_url, default_country=country)
            artist = artist or (am_meta.get("artist") or "")
            title = title or (am_meta.get("title") or "")
            if am_meta.get("artist"):
                info["artist"] = am_meta["artist"]
            if am_meta.get("title"):
                info["title"] = am_meta["title"]
            if am_meta.get("appleMusicUrl"):
                info["appleMusicUrl"] = am_meta["appleMusicUrl"]
                existing_apple_url = existing_apple_url or am_meta["appleMusicUrl"]
    elif "spotify.com" in low:
        if not artist or not title:
            sp = resolve_spotify_url(source_url)
            artist = artist or (sp.get("artist") or "")
            title = title or (sp.get("title") or "")
            if sp.get("artist"):
                info["artist"] = sp["artist"]
            if sp.get("title"):
                info["title"] = sp["title"]
    elif odesli_api_key and source_url:
        od = resolve_with_odesli(source_url, api_key=odesli_api_key)
        artist = artist or (od.get("artist") or "")
        title = title or (od.get("title") or "")
        info.update({k: v for k, v in od.items() if v})

    # 2. Search Beatport FIRST (official v4 API when logged in)
    if beatport_client is not None and beatport_client.is_configured and (artist or title):
        bp = beatport_client.search_track(artist, title)
        if bp and bp.get("beatportUrl"):
            info["beatportUrl"] = bp["beatportUrl"]
            info["beatportTrackId"] = bp.get("beatportTrackId")
            info["beatportMixName"] = bp.get("beatportMixName")
            if not info.get("artist") and not artist and bp.get("artist"):
                info["artist"] = bp["artist"]
            if not info.get("title") and not title and bp.get("title"):
                info["title"] = bp["title"]
            info["matchedPlatform"] = "beatport"
            info["notFound"] = False
            return info

    # 3. Search Apple Music SECOND
    apple_url = info.get("appleMusicUrl") or existing_apple_url
    if apple_url:
        info["appleMusicUrl"] = apple_url
        info["matchedPlatform"] = "apple_music"
        info["notFound"] = False
        return info

    if artist or title:
        am = search_itunes_track(artist, title, country=country, require_match=True)
        if am.get("appleMusicUrl"):
            info["appleMusicUrl"] = am["appleMusicUrl"]
            if not info.get("artist") and not artist and am.get("artist"):
                info["artist"] = am["artist"]
            if not info.get("title") and not title and am.get("title"):
                info["title"] = am["title"]
            info["matchedPlatform"] = "apple_music"
            info["notFound"] = False
            return info

    # 4. Not found on either Beatport or Apple Music
    info["matchedPlatform"] = "not_found"
    info["notFound"] = True
    return info


def enrich_item(
    item: dict[str, Any],
    fetch_remote: bool = True,
    country: str = DEFAULT_ITUNES_COUNTRY,
    odesli_api_key: str = "",
    beatport_client: BeatportClient | None = None,
    recheck_beatport: bool = False,
) -> bool:
    """Resolve missing streaming URLs and metadata. Returns True if item changed."""
    changed = False
    resolved = item.setdefault("resolved", {})
    source_url = (item.get("sourceUrl") or "").strip()
    source_app = (item.get("sourceApp") or "").strip()

    if source_url and "music.apple.com" in source_url and not resolved.get("appleMusicUrl"):
        resolved["appleMusicUrl"] = source_url
        changed = True
    if source_url and "beatport.com" in source_url and not resolved.get("beatportUrl"):
        resolved["beatportUrl"] = source_url
        resolved["matchedPlatform"] = "beatport"
        changed = True

    has_beatport = bool(beatport_client and beatport_client.is_configured)
    needs_beatport_recheck = bool(
        recheck_beatport
        and has_beatport
        and not resolved.get("beatportTrackId")
    )
    needs_lookup = bool(
        fetch_remote
        and (source_url or item.get("artist") or item.get("title"))
        and (
            needs_beatport_recheck
            or not resolved.get("matchedPlatform")
            or not item.get("artist")
            or not item.get("title")
        )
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
                beatport_client=beatport_client,
                existing_apple_url=resolved.get("appleMusicUrl") or "",
            )
            for key in ("appleMusicUrl", "beatportUrl", "beatportTrackId", "beatportMixName"):
                if info.get(key) and resolved.get(key) != info[key]:
                    resolved[key] = info[key]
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
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, RuntimeError) as exc:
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


def is_not_found(item: dict[str, Any]) -> bool:
    resolved = item.get("resolved") or {}
    if resolved.get("notFound") or resolved.get("matchedPlatform") == "not_found":
        return True
    return bool(
        is_youtube_source(item.get("sourceUrl") or "", item.get("sourceApp") or "")
        and not resolved.get("beatportUrl")
        and not resolved.get("appleMusicUrl")
    )


def is_youtube_not_found(item: dict[str, Any]) -> bool:
    return is_not_found(item)


def collect_not_found_items(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return all unfound tracks across pending and synced history, deduplicated newest-first."""
    by_key: dict[tuple[str, str], dict[str, Any]] = {}
    ordered = sorted(
        (x for x in items if is_not_found(x)),
        key=lambda x: str(x.get("capturedAt") or x.get("id") or ""),
        reverse=True,
    )
    for item in ordered:
        artist = (item.get("artist") or "").strip().lower()
        title = (item.get("title") or "").strip().lower()
        key = (artist, title) if (artist or title) else ("", str(item.get("id") or ""))
        if key not in by_key:
            by_key[key] = item
    return list(by_key.values())


def render_not_found(items: list[dict[str, Any]]) -> str:
    missing = collect_not_found_items(items)
    lines = [
        "# Songs Not Found (Beatport & Apple Music)",
        "",
        f"Total tracked: {len(missing)}",
        "",
    ]
    if not missing:
        lines.append("No missing tracks.")
        return "\n".join(lines) + "\n"
    for idx, item in enumerate(missing, 1):
        artist = item.get("artist") or "Unknown Artist"
        title = item.get("title") or "Untitled"
        tag_str = format_tags(item.get("tags") or {})
        captured = str(item.get("capturedAt") or "")[:10]
        status = item.get("status") or "pending"
        query = urllib.parse.quote(f"{artist} {title}".strip())
        lines.append(f"## {idx}. {artist} — {title}")
        lines.append(f"- **ID:** `{item.get('id', '')}`")
        if captured:
            lines.append(f"- **Captured:** {captured} ({status})")
        lines.append(f"- **Tags:** {tag_str}")
        if item.get("sourceUrl"):
            lines.append(f"- **Source:** {item['sourceUrl']}")
        if item.get("notes"):
            lines.append(f"- **Note:** {item['notes']}")
        lines.append(f"- **Search SoundCloud:** https://soundcloud.com/search?q={query}")
        lines.append(f"- **Search YouTube:** https://www.youtube.com/results?search_query={query}")
        lines.append("")
    return "\n".join(lines)


def render_youtube_not_found(items: list[dict[str, Any]]) -> str:
    return render_not_found(items)


def _render_checklist_item(idx: int, item: dict[str, Any]) -> list[str]:
    artist = item.get("artist") or "Unknown Artist"
    title = item.get("title") or "Untitled"
    resolved = item.get("resolved") or {}
    platform = resolved.get("matchedPlatform")
    mix = resolved.get("beatportMixName")
    mix_note = f" ({mix})" if (platform == "beatport" and mix and mix.lower() not in title.lower()) else ""
    badge = f" [{platform.replace('_', ' ').title()}]" if platform in ("beatport", "apple_music") else ""
    apple_url, beatport_url = build_search_urls(item)
    tag_str = format_tags(item.get("tags") or {})
    lines = [
        f"### {idx}. {artist} — {title}{mix_note}{badge}",
        f"- **ID:** `{item.get('id', '')}`",
        f"- **Tags:** {tag_str}",
    ]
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
    return lines


def render_checklist(items: list[dict[str, Any]]) -> str:
    lines = ["# DJ Inbox Pending Checklist", ""]
    if not items:
        lines.append("No pending tracks.")
        return "\n".join(lines) + "\n"

    beatport_items = [x for x in items if (x.get("resolved") or {}).get("matchedPlatform") == "beatport" and not is_not_found(x)]
    apple_items = [x for x in items if x not in beatport_items and not is_not_found(x)]
    missing_items = [x for x in items if is_not_found(x)]

    if beatport_items:
        lines.append("## Beatport Matches (00 DJ Inbox)")
        lines.append("")
        for idx, item in enumerate(beatport_items, 1):
            lines.extend(_render_checklist_item(idx, item))

    if apple_items:
        lines.append("## Apple Music Fallback (00 DJ Inbox)")
        lines.append("")
        for idx, item in enumerate(apple_items, 1):
            lines.extend(_render_checklist_item(idx, item))

    if missing_items:
        lines.append("## Songs Not Found (Beatport & Apple Music)")
        lines.append("")
        for idx, item in enumerate(missing_items, 1):
            artist = item.get("artist") or "Unknown Artist"
            title = item.get("title") or "Untitled"
            tag_str = format_tags(item.get("tags") or {})
            lines.append(f"### {idx}. {artist} — {title}")
            lines.append(f"- **ID:** `{item.get('id', '')}`")
            lines.append(f"- **Tags:** {tag_str}")
            if item.get("sourceUrl"):
                lines.append(f"- **Source:** {item['sourceUrl']}")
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
    parser.add_argument("--beatport-login", action="store_true", help="Log in to Beatport interactively and save OAuth token locally.")
    parser.add_argument("--recheck-beatport", action="store_true", help="Re-check all pending tracks against Beatport first.")
    parser.add_argument("--sync-playlists", action="store_true", help="Sync Beatport hits into Beatport '00 DJ Inbox' playlist.")
    parser.add_argument("--open-apple-music", action="store_true", help="Open Apple Music fallback links in Music.app.")
    parser.add_argument("--open-matches", action="store_true", help="Open Beatport matches in browser and Apple Music fallbacks in Music.app.")
    parser.add_argument("--export-checklist", metavar="FILE", help="Write pending tracks to a Markdown checklist.")
    parser.add_argument("--not-found", action="store_true", help="Print the cumulative list of all tracks not found on Beatport or Apple Music.")
    parser.add_argument("--not-found-file", metavar="FILE", help="Path for cumulative list of songs not found on Beatport or Apple Music.")
    parser.add_argument("--mark-synced", nargs="+", metavar="ID", help="Mark one or more item IDs as synced (or ALL).")
    parser.add_argument("--show-qr", action="store_true", help="Open a temporary local QR code to pair iPhone Safari.")
    args = parser.parse_args(argv)

    repo_dir = Path(__file__).resolve().parent
    env_map = load_dotenv(repo_dir / ".env")
    if args.show_qr:
        return show_setup_qr(env_map)

    beatport_token_path = repo_dir / get_setting("BEATPORT_TOKEN_FILE", env_map, DEFAULT_BEATPORT_TOKEN_FILE)
    beatport_client = BeatportClient(beatport_token_path)

    if args.beatport_login:
        username = input("Beatport username or email: ").strip()
        password = getpass.getpass("Beatport password (not saved): ")
        beatport_client.login(username, password)
        print(f"Beatport login succeeded. OAuth token saved to {beatport_token_path} (mode 600).")
        return 0

    store = build_store(env_map, args.storage)
    items = store.load()
    not_found_path = Path(args.not_found_file) if args.not_found_file else (repo_dir / DEFAULT_NOT_FOUND_FILE)

    if args.not_found:
        not_found_md = render_not_found(items)
        print(not_found_md)
        if not args.dry_run:
            not_found_path.write_text(not_found_md, encoding="utf-8")
        return 0

    if args.mark_synced:
        targets = None if "ALL" in [x.upper() for x in args.mark_synced] else set(args.mark_synced)
        updated = mark_items_synced(items, targets)
        not_found_md = render_not_found(items)
        if not args.dry_run:
            if updated > 0:
                store.save(items, not_found_md=not_found_md)
            not_found_path.write_text(not_found_md, encoding="utf-8")
        print(f"Marked {updated} item(s) as synced.")
        return 0

    pending = [x for x in items if x.get("status") == "pending"]
    country = get_setting("ITUNES_COUNTRY", env_map, DEFAULT_ITUNES_COUNTRY)
    odesli_api_key = get_setting("ODESLI_API_KEY", env_map, "")
    any_changed = False
    for item in pending:
        if enrich_item(
            item,
            fetch_remote=not args.no_resolve,
            country=country,
            odesli_api_key=odesli_api_key,
            beatport_client=beatport_client,
            recheck_beatport=args.recheck_beatport,
        ):
            any_changed = True

    all_missing = collect_not_found_items(items)
    not_found_md = render_not_found(items)
    if not args.dry_run:
        if any_changed:
            store.save(items, not_found_md=not_found_md)
        elif isinstance(store, GistStore) and all_missing:
            store.save_not_found(not_found_md)
        not_found_path.write_text(not_found_md, encoding="utf-8")

    checklist = render_checklist(pending)
    print(checklist)

    if all_missing and not args.dry_run:
        print(f"Saved {len(all_missing)} cumulative unfound track(s) to {not_found_path} (and Gist not-found.md)")

    if args.sync_playlists and not args.dry_run:
        playlist_name = get_setting("DJ_INBOX_PLAYLIST", env_map, get_setting("APPLE_MUSIC_PLAYLIST", env_map, "00 DJ Inbox"))
        bp_ids = [
            int((x.get("resolved") or {})["beatportTrackId"])
            for x in pending
            if (x.get("resolved") or {}).get("matchedPlatform") == "beatport"
            and (x.get("resolved") or {}).get("beatportTrackId")
        ]
        if bp_ids:
            if not beatport_client.is_configured:
                print("Beatport not logged in. Run: dj-sync --beatport-login", file=sys.stderr)
            else:
                pid, added_cnt, existing_cnt = beatport_client.sync_playlist(playlist_name, bp_ids)
                print(
                    f"Beatport playlist '{playlist_name}' (id={pid}): added {added_cnt} new track(s) ({existing_cnt} already present)."
                )
        else:
            print("No Beatport-matched tracks to sync.")

    if args.export_checklist:
        Path(args.export_checklist).write_text(checklist, encoding="utf-8")
        print(f"Wrote checklist to {args.export_checklist}")

    if (args.open_apple_music or args.open_matches) and pending:
        playlist_name = get_setting("APPLE_MUSIC_PLAYLIST", env_map, "00 DJ Inbox")
        opened_music = False
        for item in pending:
            if is_not_found(item):
                continue
            resolved = item.get("resolved") or {}
            if resolved.get("matchedPlatform") == "beatport":
                if args.open_matches and resolved.get("beatportUrl"):
                    subprocess.run(["open", resolved["beatportUrl"]], check=False)
                continue
            apple_url = resolved.get("appleMusicUrl") or (
                build_search_urls(item)[0] if not is_youtube_source(item.get("sourceUrl") or "", item.get("sourceApp") or "") else ""
            )
            if apple_url:
                if not opened_music:
                    ensure_apple_music_playlist(playlist_name)
                    opened_music = True
                open_in_apple_music(apple_url)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
