#!/usr/bin/env python3
"""Build a Hydra Launcher download source for lewdzone.com.

Pipeline
--------
1. Read the site sitemap index and collect every game page URL.
2. Parse each game page for its title, version, size, release date and the
   obfuscated ``/go/#t=<token>`` download buttons.
3. Resolve each token through the site's own interstitial API
   (``action=start`` -> wait -> ``action=reveal``) to get the real hoster URL.
4. Keep only hosters Hydra can download from and write the source JSON.

The script uses only the Python standard library.
"""

from __future__ import annotations

import argparse
import base64
import html
import http.cookiejar
import json
import random
import re
import sys
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit
from urllib.request import (
    HTTPCookieProcessor,
    HTTPRedirectHandler,
    Request,
    build_opener,
    urlopen,
)

BASE_URL = "https://lewdzone.com"
SITEMAP_INDEX = f"{BASE_URL}/sitemap.xml"
GO_API = f"{BASE_URL}/go/api.php"
GO_REFERER = f"{BASE_URL}/go/"

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)
HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

SOURCE_NAME = "Lewdzone"
SOURCE_DESCRIPTION = (
    "Adult games from Lewdzone with direct links on Hydra-supported hosters."
)

# Hosters Hydra can hand to a downloader. ``domains`` are checked against the
# final URL returned by the interstitial, not against the button label.
HOSTS: dict[str, dict[str, Any]] = {
    "pixeldrain": {"label": "Pixeldrain", "domains": ("pixeldrain.com",)},
    "gofile": {"label": "Gofile", "domains": ("gofile.io",)},
    "mediafire": {"label": "Mediafire", "domains": ("mediafire.com",)},
    "vikingfile": {
        "label": "Vikingfile",
        "domains": ("vikingfile.com", "vik1ngfile.site"),
    },
    "datanodes": {"label": "Datanodes", "domains": ("datanodes.to",)},
    "rootz": {"label": "Rootz", "domains": ("rootz.so",)},
    "1fichier": {"label": "1fichier", "domains": ("1fichier.com",)},
    "filekeeper": {"label": "FileKeeper", "domains": ("filekeeper.net",)},
    "fileknot": {"label": "Fileknot", "domains": ("fileknot.io",)},
    "transfaze": {"label": "Transfaze", "domains": ("transfaze.com",)},
    "archive": {"label": "Archive.org", "domains": ("archive.org",)},
    "fuckingfast": {
        "label": "FuckingFast",
        "domains": ("fuckingfast.co", "fuckingfast.net"),
    },
}
HOST_ORDER = {name: index for index, name in enumerate(HOSTS)}

# Hosters Hydra can resolve without a paid debrid account. Transfaze and
# 1fichier are recognised so they can be skipped, but they are not source
# targets: Hydra has no downloader for them.
HYDRA_SUPPORTED_HOSTS = frozenset(
    {
        "pixeldrain",
        "gofile",
        "mediafire",
        "vikingfile",
        "datanodes",
        "rootz",
        "filekeeper",
        "fileknot",
        "archive",
        "fuckingfast",
    }
)

PLATFORMS = {"windows": 0, "linux": 1, "mac": 2, "android": 3, "ios": 4}
PLATFORM_LABEL = {
    "windows": "Windows",
    "linux": "Linux",
    "mac": "Mac",
    "android": "Android",
    "ios": "iOS",
}

# Labels that describe something other than the base game archive.
SKIP_LABEL_RE = re.compile(
    r"(?:"
    r"split|"
    r"\bpart\s*\d+\b|"
    r"\bupdate(?:\s+only)?\b|"
    r"soundtrack|\bost\b|"
    r"walkthrough|"
    r"cheat|"
    r"\bmod\b|"
    r"patch|"
    r"\bsave\b|"
    r"gallery|"
    r"artbook|"
    r"hotfix|"
    r"\bfix\b"
    r")",
    re.IGNORECASE,
)

TOKEN_RE = re.compile(
    r'<span class="(windows|mac|linux|android|ios|cg)">'
    r'|<a class="downloadLink d-([^"]+)" '
    r'href="https://lewdzone\.com/go/#t=([^"]+)"[^>]*>(.*?)</a>',
    re.DOTALL,
)

# Current pages use relative /go/#t= links with lz-dl classes instead of the
# old downloadLink/d-* markup. The token itself still carries host/platform.
NEW_TOKEN_RE = re.compile(
    r'<a\b(?=[^>]*\bclass="[^"]*\blz-dl\b[^"]*")'
    r'(?=[^>]*\bhref="/go/#t=([^"]+)")[^>]*>(.*?)</a>',
    re.DOTALL | re.IGNORECASE,
)

DATE_FORMATS = (
    "%d %B, %Y",
    "%d %B %Y",
    "%B %d, %Y",
    "%B %d %Y",
    "%d %b, %Y",
    "%d %b %Y",
    "%b %d, %Y",
    "%b %d %Y",
    "%Y-%m-%d",
    "%d/%m/%Y",
    "%d-%m-%Y",
)


def log(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def fetch(url: str, *, retries: int = 4, timeout: int = 45) -> str:
    last_error: Exception | None = None
    for attempt in range(retries):
        try:
            request = Request(url, headers=HEADERS)
            with urlopen(request, timeout=timeout) as response:
                return response.read().decode("utf-8", "ignore")
        except HTTPError as error:
            last_error = error
            if attempt + 1 < retries:
                retry_after = ""
                if error.headers:
                    retry_after = (error.headers.get("Retry-After") or "").strip()
                if error.code == 429:
                    delay = (
                        float(retry_after)
                        if retry_after.isdigit()
                        else 30.0 * (attempt + 1)
                    )
                elif error.code in (403, 503):
                    delay = 15.0 * (attempt + 1)
                else:
                    delay = 1.5 * (attempt + 1) + random.random()
                time.sleep(min(delay, 120.0))
        except (URLError, TimeoutError, OSError) as error:
            last_error = error
            if attempt + 1 < retries:
                time.sleep(1.5 * (attempt + 1) + random.random())
    raise RuntimeError(f"Failed to fetch {url}: {last_error}")


def post_json(url: str, payload: dict[str, Any], *, retries: int = 4) -> dict[str, Any]:
    body = json.dumps(payload).encode("utf-8")
    headers = {**HEADERS, "Content-Type": "application/json", "Referer": GO_REFERER}
    last_error: Exception | None = None
    for attempt in range(retries):
        try:
            request = Request(url, data=body, headers=headers, method="POST")
            with urlopen(request, timeout=45) as response:
                return json.loads(response.read().decode("utf-8", "ignore"))
        except (HTTPError, URLError, TimeoutError, OSError, ValueError) as error:
            last_error = error
            if attempt + 1 < retries:
                time.sleep(1.5 * (attempt + 1) + random.random())
    raise RuntimeError(f"Request to {url} failed: {last_error}")


def decode_token(token: str) -> dict[str, Any]:
    parts = token.split(".")
    if len(parts) < 2:
        return {}
    encoded = parts[1]
    encoded += "=" * (-len(encoded) % 4)
    try:
        return json.loads(base64.urlsafe_b64decode(encoded))
    except (ValueError, json.JSONDecodeError):
        return {}


def clean_title(raw: str) -> str:
    title = html.unescape(re.sub(r"<[^>]+>", " ", raw))
    title = re.sub(r"\s+", " ", title).strip()
    title = re.sub(
        r"\s*\[(?:abandoned|finished|completed|ongoing|on\s+hold|discontinued|hiatus)\]\s*",
        " ",
        title,
        flags=re.IGNORECASE,
    )
    # Old pages used " - Version:", current pages render a separate pill.
    title = re.split(r"\s*(?:[-\u2013\u2014]\s*)?Version\s*:", title, flags=re.IGNORECASE)[0]
    title = re.sub(r"\s*(?:free\s+)?download\s*$", "", title, flags=re.IGNORECASE)
    title = re.sub(r"\s+", " ", title).strip(" -\u2013\u2014")
    return title


def clean_version(raw: str) -> str:
    version = html.unescape(re.sub(r"<[^>]+>", " ", raw))
    version = re.sub(
        r"\s*\((?:ongoing|completed|finished|abandoned|on\s+hold|discontinued)\)\s*",
        "",
        version,
        flags=re.IGNORECASE,
    )
    version = re.sub(r"\s+", " ", version).strip(" -\u2013\u2014:")
    return version


def parse_date(raw: str | None) -> str | None:
    if not raw:
        return None
    value = re.sub(r"(\d+)(?:st|nd|rd|th)\b", r"\1", raw.strip(), flags=re.IGNORECASE)
    value = re.sub(r"\s+", " ", value)
    for date_format in DATE_FORMATS:
        try:
            parsed = datetime.strptime(value, date_format)
        except ValueError:
            continue
        return parsed.replace(tzinfo=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return None


def normalize_size(value: str) -> str:
    """Normalise the size strings found on game pages (commas, stray dots)."""
    size = value.strip()
    if not size or size.upper() in {"N/A", "NA", "UNKNOWN"}:
        return "N/A"
    # Thousands separators: 1,006.23 MB -> 1006.23 MB.
    size = re.sub(r"(?<=\d),(?=\d{3}(?:\.\d+)?\s*(?:[KMGT]i?B|bytes)\b)", "", size)
    # Decimal commas: 1,73 GB -> 1.73 GB.
    size = re.sub(r"(?<=\d),(?=\d{1,2}\s*(?:[KMGT]i?B|bytes)\b)", ".", size)
    # Stray dots before the unit: 385. MB -> 385 MB, 535.5. MB -> 535.5 MB.
    size = re.sub(r"\.+(?=\s*(?:[KMGT]i?B|bytes)\b)", "", size)
    size = re.sub(r"\s+", " ", size).strip()
    size = re.sub(r"([KMGT])iB", r"\1B", size, flags=re.IGNORECASE)
    size = re.sub(r"\s*([KMGT]B|BYTES)$", r" \1", size, flags=re.IGNORECASE).strip()
    return size.upper()


def parse_size(page: str) -> str:
    match = re.search(
        r"(?:Game\s+)?Size:\s*([0-9][0-9.,]*\s*(?:[KMGT]i?B|bytes))",
        page,
        re.IGNORECASE,
    )
    if not match:
        # Current pages render facts as <dt>Size</dt><dd>5.20 GB</dd>.
        match = re.search(
            r"<dt[^>]*>\s*Size\s*</dt>\s*<dd[^>]*>(.*?)</dd>",
            page,
            re.DOTALL | re.IGNORECASE,
        )
        if not match:
            return "N/A"
        value = html.unescape(re.sub(r"<[^>]+>", " ", match.group(1)))
        value = re.sub(r"\s+", " ", value).strip()
        return normalize_size(value)
    return normalize_size(match.group(1))


def normalize_hoster_url(url: str) -> str:
    """Rewrite links into the exact shape Hydra's hoster handlers accept."""
    parts = urlsplit(url)
    if parts.scheme == "http":
        parts = parts._replace(scheme="https")
    hostname = (parts.hostname or "").lower()
    segments = [segment for segment in parts.path.split("/") if segment]

    if hostname == "mediafire.com":
        parts = parts._replace(netloc=parts.netloc.replace("mediafire.com", "www.mediafire.com", 1))
    elif hostname == "rootz.so":
        parts = parts._replace(netloc=parts.netloc.replace("rootz.so", "www.rootz.so", 1))
    elif hostname == "gofile.io":
        query = parse_qs(parts.query)
        if not segments and "c" in query:
            content_id = query.pop("c")[0]
            parts = parts._replace(path=f"/d/{content_id}", query=urlencode(query, doseq=True))
    elif hostname == "pixeldrain.com":
        if len(segments) >= 3 and segments[0] == "api" and segments[1] == "file":
            parts = parts._replace(path=f"/u/{segments[2]}")
    return urlunsplit(parts)


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def resolve_fileknot(url: str) -> str:
    """Follow Fileknot's free-download handshake to the CDN file URL."""
    parts = urlsplit(url)
    if (parts.hostname or "").lower() not in {"fileknot.io", "www.fileknot.io"}:
        return url
    opener = build_opener(
        HTTPCookieProcessor(http.cookiejar.CookieJar()), _NoRedirect()
    )
    request = Request(url, headers=HEADERS)
    try:
        with opener.open(request, timeout=45) as response:
            page = response.read().decode("utf-8", "ignore")
    except (HTTPError, URLError, TimeoutError):
        return url

    match = re.search(r'var nextLink = "([^"]+)"', page)
    if not match:
        return url
    try:
        next_url = json.loads(f'"{match.group(1)}"')
    except json.JSONDecodeError:
        return url

    # Fileknot only redirects to its CDN after the 15-second free-download
    # countdown has elapsed; requesting earlier just returns the page again.
    time.sleep(16)
    try:
        with opener.open(Request(next_url, headers=HEADERS), timeout=45) as response:
            location = response.geturl()
            content_type = response.headers.get("Content-Type", "")
    except HTTPError as error:
        location = error.headers.get("Location", "")
        content_type = error.headers.get("Content-Type", "")
    except (URLError, TimeoutError):
        return url

    hostname = (urlsplit(location).hostname or "").lower()
    if hostname and hostname != "fileknot.io" and "fileknot.io" in hostname:
        return location
    if content_type and not content_type.startswith("text/html"):
        return location
    return url


def fileknot_page_url(url: str) -> str | None:
    """Turn a Fileknot CDN URL back into its download page URL."""
    parts = urlsplit(url)
    hostname = (parts.hostname or "").lower()
    if hostname == "fileknot.io":
        return url
    if not hostname.endswith(".fileknot.io"):
        return None
    prefix = "/token/download/free"
    if not parts.path.startswith(prefix):
        return None
    return urlunsplit(("https", "fileknot.io", parts.path[len(prefix) :], "", ""))


def refresh_fileknot_entries(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Refresh CDN tokens for Fileknot entries already in the source."""
    pages = sorted(
        {
            page
            for entry in entries
            for uri in entry.get("uris") or []
            if (page := fileknot_page_url(uri))
        }
    )
    if not pages:
        return entries

    log(f"Refreshing {len(pages)} Fileknot download links...")
    with ThreadPoolExecutor(max_workers=10) as pool:
        refreshed = dict(zip(pages, pool.map(resolve_fileknot, pages)))
    for entry in entries:
        uris = []
        for uri in entry.get("uris") or []:
            page = fileknot_page_url(uri)
            replacement = refreshed.get(page or "")
            if replacement and (urlsplit(replacement).hostname or "") != "fileknot.io":
                uris.append(replacement)
            else:
                uris.append(uri)
        entry["uris"] = uris
    return entries


def downloader_for_url(url: str) -> str | None:
    try:
        parsed = urlsplit(url)
    except ValueError:
        return None
    hostname = (parsed.hostname or "").lower()
    if hostname.startswith("www."):
        hostname = hostname[4:]
    segments = [segment for segment in parsed.path.split("/") if segment]

    for name, meta in HOSTS.items():
        if not any(hostname == domain or hostname.endswith("." + domain) for domain in meta["domains"]):
            continue
        if name in ("gofile", "rootz") and (len(segments) < 2 or segments[0] != "d"):
            return None
        if name == "pixeldrain" and (len(segments) < 2 or segments[0] != "u"):
            return None
        if name == "mediafire" and (len(segments) < 2 or segments[0] != "file"):
            return None
        if name == "archive" and not parsed.path.startswith("/download/"):
            return None
        return name
    return None


def is_direct_fileknot(url: str) -> bool:
    """Fileknot page URLs need a browser handshake; only CDN URLs are usable."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    hostname = (parts.hostname or "").lower()
    return hostname.endswith(".fileknot.io") and parts.path.startswith(
        "/token/download/free"
    )


def is_usable_uri(url: str) -> bool:
    host = downloader_for_url(url)
    if host is None or host not in HYDRA_SUPPORTED_HOSTS:
        return False
    if host == "fileknot":
        return is_direct_fileknot(url)
    return True


# Hosters that Hydra resolves locally. They are the most reliable choices, so
# they are kept ahead of server-unlocked hosters when both are available.
RELIABLE_HOSTS = frozenset({"pixeldrain", "gofile", "fileknot"})

# Hosters whose file pages can be checked without a browser. Datanodes and
# gofile are skipped: their APIs require a browser or a guest token.
CHECKABLE_HOSTS = frozenset({"pixeldrain", "vikingfile", "mediafire"})
LINK_CACHE_TTL = 7 * 24 * 60 * 60


def _http_status(url: str, *, timeout: int = 25, read: int = 20000) -> tuple[int | str, str]:
    try:
        request = Request(url, headers=HEADERS)
        with urlopen(request, timeout=timeout) as response:
            return response.status, response.read(read).decode("utf-8", "replace")
    except HTTPError as error:
        return error.code, error.read(4000).decode("utf-8", "replace")
    except (URLError, TimeoutError, OSError) as error:
        return "ERR", f"{type(error).__name__}: {error}"[:120]


def link_is_alive(url: str) -> tuple[bool, str]:
    """Return ``(alive, reason)`` for hosters with a cheap existence check.

    Unknown responses are treated as alive so a temporary hoster outage does
    not remove a working link from the source.
    """
    host = downloader_for_url(url)
    if host not in CHECKABLE_HOSTS:
        return True, "skipped"

    if host == "pixeldrain":
        file_id = urlsplit(url).path.rstrip("/").split("/")[-1]
        status, body = _http_status(f"https://pixeldrain.com/api/file/{file_id}/info")
        if status == 404:
            return False, "404"
        if status != 200:
            return True, f"unknown-{status}"
        try:
            info = json.loads(body)
        except json.JSONDecodeError:
            return True, "ok-unparsed"
        if info.get("availability") or info.get("can_download") is False:
            return False, f"unavailable:{info.get('availability')}"
        return True, "ok"

    status, body = _http_status(url)
    if host == "vikingfile":
        if status == 404 or "file not found" in body.lower():
            return False, "404"
        return True, "ok" if status == 200 else f"unknown-{status}"

    # mediafire serves a Cloudflare challenge to non-browser clients. A 403 is
    # therefore inconclusive and must not remove the link.
    if status == 404:
        return False, "404"
    if status == 403:
        return True, "cloudflare"
    if status != 200:
        return True, f"unknown-{status}"
    lowered = body.lower()
    for marker in (
        "file removed",
        "file has been removed",
        "invalid or deleted",
        "no longer available",
        "file not found",
        "deleted",
    ):
        if marker in lowered:
            return False, marker
    return True, "ok"


def load_link_cache(path: Path) -> dict[str, dict[str, Any]]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    links = payload.get("links")
    return links if isinstance(links, dict) else {}


def save_link_cache(path: Path, links: dict[str, dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"updated": datetime.now(timezone.utc).isoformat(), "links": links}
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    temporary.replace(path)


def select_hoster_uris(
    uris: list[str], *, keep_all_hosters: bool = False
) -> list[str]:
    """Prefer local hosters, but keep the rest when nothing else survives."""
    usable = [uri for uri in uris if is_usable_uri(uri)]
    if keep_all_hosters:
        return usable
    reliable = [
        uri for uri in usable if downloader_for_url(uri) in RELIABLE_HOSTS
    ]
    return reliable or usable


def apply_hoster_policy(
    entries: list[dict[str, Any]], *, keep_all_hosters: bool = False
) -> list[dict[str, Any]]:
    kept: list[dict[str, Any]] = []
    for entry in entries:
        uris = select_hoster_uris(
            entry.get("uris") or [], keep_all_hosters=keep_all_hosters
        )
        if not uris:
            continue
        updated = dict(entry)
        updated["uris"] = uris
        kept.append(updated)
    return kept


def verify_entries(
    entries: list[dict[str, Any]],
    cache_path: Path,
    *,
    workers: int = 8,
    keep_all_hosters: bool = False,
) -> list[dict[str, Any]]:
    """Drop links that the hoster explicitly reports as missing."""
    cache = load_link_cache(cache_path)
    now = time.time()
    urls = sorted({uri for entry in entries for uri in entry["uris"]})
    pending = [
        url
        for url in urls
        if downloader_for_url(url) in CHECKABLE_HOSTS
        and (
            url not in cache
            or now - float(cache[url].get("checked_at", 0)) > LINK_CACHE_TTL
        )
    ]

    if pending:
        log(f"Checking {len(pending)} links ({len(urls) - len(pending)} cached)...")
        with ThreadPoolExecutor(max_workers=workers) as executor:
            futures = {executor.submit(link_is_alive, url): url for url in pending}
            for index, future in enumerate(as_completed(futures), start=1):
                url = futures[future]
                try:
                    alive, reason = future.result()
                except Exception as error:  # noqa: BLE001 - keep the link on any check failure
                    alive, reason = True, f"error:{type(error).__name__}"
                cache[url] = {"alive": alive, "reason": reason, "checked_at": now}
                if index % 2000 == 0:
                    log(f"  checked {index}/{len(pending)}")
        save_link_cache(cache_path, cache)

    kept: list[dict[str, Any]] = []
    removed = 0
    dropped = 0
    for entry in entries:
        alive = [
            uri
            for uri in entry["uris"]
            if cache.get(uri, {}).get("alive", True)
        ]
        uris = select_hoster_uris(alive, keep_all_hosters=keep_all_hosters)
        removed += len(entry["uris"]) - len(uris)
        if not uris:
            dropped += 1
            continue
        updated = dict(entry)
        updated["uris"] = uris
        kept.append(updated)

    log(f"Link check removed {removed} dead links and {dropped} empty entries")
    return kept


def label_remainder(host: str, label: str) -> str:
    display = HOSTS[host]["label"]
    remainder = re.sub(rf"^\s*{re.escape(display)}\s*", "", label, count=1, flags=re.IGNORECASE)
    remainder = re.sub(r"\s+", " ", remainder).strip()
    return remainder


def label_score(remainder: str) -> int:
    lowered = remainder.lower()
    if not lowered:
        return 0
    if "game+crack" in lowered:
        return 1
    if "compressed" in lowered:
        return 2
    if "(" in lowered:
        return 4
    return 3


def _fact(page: str, label: str) -> str:
    """Read a <dt>Label</dt><dd>value</dd> fact from the current layout."""
    match = re.search(
        rf"<dt[^>]*>\s*{re.escape(label)}\s*</dt>\s*<dd[^>]*>(.*?)</dd>",
        page,
        re.DOTALL | re.IGNORECASE,
    )
    if not match:
        return ""
    value = html.unescape(re.sub(r"<[^>]+>", " ", match.group(1)))
    return re.sub(r"\s+", " ", value).strip()


def parse_game(url: str, page: str, fallback_date: str | None = None) -> dict[str, Any] | None:
    heading = re.search(r"<h1[^>]*>(.*?)</h1>", page, re.DOTALL)
    if not heading:
        return None

    # Current pages put status/version pills inside the h1. Only the text
    # before the pill container is the game title.
    heading_html = re.split(r'<span class="mt-3', heading.group(1), maxsplit=1)[0]
    base_title = clean_title(heading_html)
    if not base_title:
        return None

    version = ""
    for pattern in (
        r"Current Game Version:\s*([^<(]+)",
        r"<dt[^>]*>\s*Version\s*</dt>\s*<dd[^>]*>(.*?)</dd>",
        r"Version:\s*([^<\-\n]+)",
    ):
        match = re.search(pattern, page, re.DOTALL | re.IGNORECASE)
        if match:
            version = clean_version(match.group(1))
            if version:
                break

    release_match = re.search(
        r"Release Date:\s*([0-9]{1,2}\s+[A-Za-z]+,?\s+[0-9]{4}|[A-Za-z]+\s+[0-9]{1,2},?\s+[0-9]{4}|[0-9]{4}-[0-9]{2}-[0-9]{2})",
        page,
        re.IGNORECASE,
    )
    upload_date = parse_date(release_match.group(1)) if release_match else None
    if upload_date is None:
        for label in ("Updated", "Released"):
            value = _fact(page, label)
            if value:
                upload_date = parse_date(value)
                if upload_date:
                    break
    if upload_date is None and fallback_date:
        upload_date = fallback_date

    candidates: list[dict[str, Any]] = []
    seen_tokens: set[str] = set()
    current_platform: str | None = None
    for match in TOKEN_RE.finditer(page):
        platform_span, host_class, token, inner = match.groups()
        if platform_span:
            current_platform = platform_span
            continue

        payload = decode_token(token)
        host = str(payload.get("h") or host_class or "").lower()
        if host not in HYDRA_SUPPORTED_HOSTS:
            continue

        platform = str(payload.get("p") or current_platform or "windows").lower()
        if platform == "cg":
            continue

        label = html.unescape(re.sub(r"<[^>]+>", "", inner)).strip()
        remainder = label_remainder(host, label)
        if SKIP_LABEL_RE.search(remainder):
            continue

        candidates.append(
            {
                "token": token,
                "host": host,
                "platform": platform if platform in PLATFORMS else "windows",
                "score": label_score(remainder),
                "label": label,
                "version": str(payload.get("r") or "").strip(),
            }
        )
        seen_tokens.add(token)

    for match in NEW_TOKEN_RE.finditer(page):
        token, inner = match.groups()
        if token in seen_tokens:
            continue
        payload = decode_token(token)
        host = str(payload.get("h") or "").lower()
        if host not in HYDRA_SUPPORTED_HOSTS:
            continue

        platform = str(payload.get("p") or "windows").lower()
        if platform == "cg":
            continue

        label = html.unescape(re.sub(r"<[^>]+>", "", inner)).strip()
        remainder = label_remainder(host, label)
        if SKIP_LABEL_RE.search(remainder):
            continue

        candidates.append(
            {
                "token": token,
                "host": host,
                "platform": platform if platform in PLATFORMS else "windows",
                "score": label_score(remainder),
                "label": label,
                "version": str(payload.get("r") or "").strip(),
            }
        )
        seen_tokens.add(token)

    if not candidates:
        return None

    if not version:
        for candidate in candidates:
            if candidate.get("version"):
                version = clean_version(candidate["version"])
                break

    title = f"{base_title} [{version}]" if version else base_title

    return {
        "url": url,
        "title": title,
        "version": version,
        "fileSize": parse_size(page),
        "uploadDate": upload_date,
        "candidates": candidates,
    }


def normalize_iso(value: str | None) -> str | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def discover_game_urls(sitemaps: int | None, limit: int | None) -> list[tuple[str, str | None]]:
    index = fetch(SITEMAP_INDEX)
    locations = re.findall(r"<loc>\s*([^<\s]+)\s*</loc>", index)
    game_maps = [loc for loc in locations if re.search(r"/lz_games-sitemap\d*\.xml$", loc)]
    game_maps.sort(key=lambda value: int(re.search(r"sitemap(\d*)\.xml$", value).group(1) or 1))

    if sitemaps:
        game_maps = game_maps[:sitemaps]

    games: list[tuple[str, str | None]] = []
    seen: set[str] = set()
    for sitemap_url in game_maps:
        text = fetch(sitemap_url)
        for block in re.findall(r"<url>(.*?)</url>", text, re.DOTALL):
            loc_match = re.search(r"<loc>\s*([^<\s]+)\s*</loc>", block)
            if not loc_match:
                continue
            loc = loc_match.group(1)
            if "/game/" not in loc or loc in seen:
                continue
            seen.add(loc)
            lastmod_match = re.search(r"<lastmod>\s*([^<\s]+)\s*</lastmod>", block)
            games.append((loc, normalize_iso(lastmod_match.group(1)) if lastmod_match else None))
            if limit and len(games) >= limit:
                return games
    return games


def load_cache(path: Path) -> dict[str, str]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    tokens = data.get("tokens", {})
    return {key: value for key, value in tokens.items() if isinstance(value, str) and value}


def save_cache(path: Path, cache: dict[str, str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"updated": datetime.now(timezone.utc).isoformat(), "tokens": cache}
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(payload), encoding="utf-8")
    temporary.replace(path)


def start_token(token: str) -> dict[str, Any] | None:
    try:
        return post_json(GO_API, {"action": "start", "token": token})
    except RuntimeError:
        return None


def reveal_token(token: str, ticket: str) -> dict[str, Any] | None:
    try:
        return post_json(GO_API, {"action": "reveal", "token": token, "ticket": ticket})
    except RuntimeError:
        return None


def resolve_tokens(
    tokens: Iterable[str],
    cache: dict[str, str],
    cache_path: Path,
    *,
    batch_size: int = 30,
) -> None:
    # Drop stale Fileknot page URLs and other unusable cache entries so they
    # are retried instead of silently producing undownloadable source entries.
    for token, url in list(cache.items()):
        if not is_usable_uri(url):
            cache.pop(token, None)

    pending = sorted({token for token in tokens if token not in cache})
    if not pending:
        return

    log(f"Resolving {len(pending)} download tokens ({len(cache)} cached)...")

    def wait_seconds(start: dict[str, Any]) -> int:
        try:
            return int(float(start.get("wait") or 3))
        except (TypeError, ValueError):
            return 3

    def run_batch(batch: list[str]) -> None:
        starts = list(executor.map(start_token, batch))
        waits = [
            wait_seconds(start)
            for start in starts
            if start and start.get("ok")
        ]
        time.sleep(min(max(waits, default=3), 15) + 1)

        pairs = [
            (token, start.get("ticket"))
            for token, start in zip(batch, starts)
            if start and start.get("ok") and start.get("ticket")
        ]
        results = list(executor.map(lambda pair: reveal_token(*pair), pairs))
        revealed = []
        for (token, _), result in zip(pairs, results):
            if result and result.get("ok") and result.get("url"):
                url = normalize_hoster_url(str(result["url"]).strip().strip("\r\n"))
                revealed.append((token, url))
        resolved = list(
            executor.map(
                lambda pair: (pair[0], resolve_fileknot(pair[1])), revealed
            )
        )
        for token, url in resolved:
            if url.startswith("http") and is_usable_uri(url):
                cache[token] = url

    with ThreadPoolExecutor(max_workers=batch_size) as executor:
        done = 0
        for batch_index, offset in enumerate(range(0, len(pending), batch_size)):
            batch = pending[offset : offset + batch_size]
            run_batch(batch)
            done += len(batch)
            if batch_index % 10 == 0:
                save_cache(cache_path, cache)
            log(f"  resolved {done}/{len(pending)} tokens")

        failed = [token for token in pending if token not in cache]
        if failed:
            log(f"Retrying {len(failed)} unresolved tokens...")
            for offset in range(0, len(failed), max(10, batch_size // 2)):
                run_batch(failed[offset : offset + max(10, batch_size // 2)])
        save_cache(cache_path, cache)
        log(f"  resolved {sum(1 for token in pending if token in cache)}/{len(pending)} tokens")


def select_primary_tokens(
    games: list[dict[str, Any]], *, all_platforms: bool
) -> list[str]:
    """One token per game/platform/hoster keeps the reveal queue small."""
    tokens: list[str] = []
    for game in games:
        candidates = game["candidates"]
        if not all_platforms:
            best_platform = min(
                (candidate["platform"] for candidate in candidates),
                key=lambda value: PLATFORMS.get(value, 99),
            )
            candidates = [
                candidate
                for candidate in candidates
                if candidate["platform"] == best_platform
            ]

        best: dict[tuple[str, str], dict[str, Any]] = {}
        for candidate in candidates:
            key = (candidate["platform"], candidate["host"])
            current = best.get(key)
            if current is None or candidate["score"] < current["score"]:
                best[key] = candidate
        tokens.extend(candidate["token"] for candidate in best.values())
    return tokens


def select_backup_tokens(
    games: list[dict[str, Any]], cache: dict[str, str]
) -> list[str]:
    """Every still-unresolved candidate for games that produced no entry."""
    return [
        candidate["token"]
        for game in games
        for candidate in game["candidates"]
        if candidate["token"] not in cache
    ]


def build_entries(
    games: list[dict[str, Any]],
    cache: dict[str, str],
    *,
    all_platforms: bool,
) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    seen: set[tuple[str, tuple[str, ...]]] = set()

    for game in games:
        resolved: dict[str, list[tuple[int, str, str]]] = defaultdict(list)
        for candidate in game["candidates"]:
            cached = cache.get(candidate["token"])
            if not cached:
                continue
            url = normalize_hoster_url(cached)
            host = downloader_for_url(url)
            if not host or not is_usable_uri(url):
                continue
            resolved[candidate["platform"]].append(
                (candidate["score"], host, url)
            )

        if not resolved:
            continue

        platforms = sorted(resolved, key=lambda value: PLATFORMS.get(value, 99))
        if not all_platforms:
            platforms = platforms[:1]

        for platform in platforms:
            best: dict[str, tuple[int, str]] = {}
            for score, host, url in resolved[platform]:
                if host not in best or score < best[host][0]:
                    best[host] = (score, url)

            uris: list[str] = []
            for host in sorted(best, key=lambda value: HOST_ORDER.get(value, 99)):
                url = best[host][1]
                if url not in uris:
                    uris.append(url)

            if not uris:
                continue

            title = game["title"]
            if platform != "windows":
                title = f"{title} ({PLATFORM_LABEL.get(platform, platform.title())})"

            key = (title, tuple(uris))
            if key in seen:
                continue
            seen.add(key)

            entries.append(
                {
                    "title": title,
                    "fileSize": game["fileSize"],
                    "uploadDate": game["uploadDate"],
                    "uris": uris,
                    "repackLinkSource": game["url"],
                }
            )

    entries.sort(key=lambda entry: entry["title"].casefold())
    return entries


def validate(entries: list[dict[str, Any]]) -> list[str]:
    problems: list[str] = []
    if len(SOURCE_NAME) > 24:
        problems.append("source name is longer than 24 characters")
    if len(SOURCE_DESCRIPTION) > 100:
        problems.append("source description is longer than 100 characters")
    if len(entries) < 30:
        problems.append(f"only {len(entries)} games; the library requires at least 30")

    seen: set[tuple[str, tuple[str, ...]]] = set()
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            problems.append(f"entry {index}: expected an object")
            continue
        title = entry.get("title")
        uris = entry.get("uris")
        if not isinstance(title, str) or not title.strip():
            problems.append(f"entry {index}: missing title")
        if not isinstance(uris, list) or not uris:
            problems.append(f"entry {index}: missing uris")
            continue
        if len(set(uris)) != len(uris):
            problems.append(f"entry {index}: duplicate uris")
        for uri in uris:
            if not isinstance(uri, str) or not uri.startswith("https://"):
                problems.append(f"entry {index}: invalid uri {uri!r}")
            elif not is_usable_uri(uri):
                problems.append(f"entry {index}: unsupported or unusable uri {uri!r}")
        file_size = entry.get("fileSize")
        if not isinstance(file_size, str) or not file_size.strip():
            problems.append(f"entry {index}: missing fileSize")
        elif file_size != "N/A" and not re.fullmatch(
            r"[0-9]+(?:\.[0-9]+)? (?:KB|MB|GB|TB|BYTES)", file_size
        ):
            problems.append(f"entry {index}: invalid fileSize {file_size!r}")
        upload_date = entry.get("uploadDate")
        if upload_date is not None and not re.fullmatch(
            r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", str(upload_date)
        ):
            problems.append(f"entry {index}: invalid uploadDate {upload_date!r}")
        source_url = entry.get("repackLinkSource")
        if not isinstance(source_url, str) or not source_url.startswith(BASE_URL + "/game/"):
            problems.append(f"entry {index}: invalid repackLinkSource {source_url!r}")
        key = (str(title), tuple(uris))
        if key in seen:
            problems.append(f"entry {index}: duplicate entry")
        seen.add(key)
    return problems


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sitemaps", type=int, default=None, help="limit the number of game sitemaps")
    parser.add_argument("--limit", type=int, default=None, help="limit the number of game pages")
    parser.add_argument("--output", type=Path, default=Path("lewdzone.json"))
    parser.add_argument("--cache", type=Path, default=Path("cache/lewdzone_tokens.json"))
    parser.add_argument("--workers", type=int, default=8, help="page fetch workers")
    parser.add_argument("--resolve-batch", type=int, default=30, help="tokens resolved per batch")
    parser.add_argument("--all-platforms", action="store_true", help="emit one entry per platform")
    parser.add_argument(
        "--keep-all-hosters",
        action="store_true",
        help="keep datanodes/vikingfile/mediafire even when pixeldrain or gofile is available",
    )
    parser.add_argument(
        "--verify-links",
        action="store_true",
        help="check pixeldrain/vikingfile/mediafire links and drop missing files",
    )
    parser.add_argument(
        "--link-cache",
        type=Path,
        default=Path("cache/link_status.json"),
        help="link verification cache",
    )
    parser.add_argument(
        "--incremental",
        action="store_true",
        help="only fetch game pages whose sitemap lastmod changed",
    )
    parser.add_argument(
        "--state",
        type=Path,
        default=Path("cache/lastmods.json"),
        help="sitemap lastmod state for incremental updates",
    )
    parser.add_argument(
        "--max-changed",
        type=int,
        default=0,
        help="cap incremental page fetches per run (0 = no cap)",
    )
    parser.add_argument(
        "--page-delay",
        type=float,
        default=0.0,
        help="seconds to wait before each page fetch",
    )
    parser.add_argument(
        "--prune-cache",
        action="store_true",
        help="drop cache entries for games and links no longer in the source",
    )
    parser.add_argument("--dry-run", action="store_true", help="parse pages but do not resolve or write")
    parser.add_argument("--allow-small", action="store_true", help="write even with fewer than 30 games")
    parser.add_argument("--check", action="store_true", help="validate --output instead of building")
    return parser.parse_args()


def check_source(path: Path) -> int:
    try:
        source = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        log(f"Cannot read {path}: {error}")
        return 1
    if not isinstance(source, dict):
        log(f"Cannot read {path}: expected a JSON object")
        return 1
    name = source.get("name", "")
    entries = source.get("downloads", [])
    if not isinstance(entries, list):
        log(f"Cannot read {path}: downloads must be a list")
        return 1
    problems = validate(entries)
    if not isinstance(name, str) or not name.strip():
        problems.insert(0, "missing source name")
    elif len(name) > 24:
        problems.insert(0, "source name is longer than 24 characters")
    if problems:
        for problem in problems:
            log(f"validation: {problem}")
        return 1
    log(f"{path} is valid: {len(entries)} entries")
    return 0


def load_game(
    item: tuple[str, str | None], page_delay: float = 0.0
) -> dict[str, Any] | None:
    url, lastmod = item
    if page_delay > 0:
        time.sleep(page_delay + random.random() * page_delay)
    return parse_game(url, fetch(url), lastmod)


def normalize_lastmod(value: str | None) -> str:
    return (value or "")[:10]


def load_lastmods(path: Path) -> dict[str, str]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    games = payload.get("games")
    if not isinstance(games, dict):
        return {}
    return {str(url): str(lastmod) for url, lastmod in games.items()}


def save_lastmods(path: Path, lastmods: dict[str, str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "updated": datetime.now(timezone.utc).isoformat(),
        "games": lastmods,
    }
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    temporary.replace(path)


def load_existing_entries(path: Path) -> list[dict[str, Any]]:
    try:
        source = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    if not isinstance(source, dict):
        return []
    entries = source.get("downloads")
    if not isinstance(entries, list):
        return []
    return [entry for entry in entries if isinstance(entry, dict)]


def parse_games(
    items: list[tuple[str, str | None]], *, workers: int, page_delay: float = 0.0
) -> list[dict[str, Any]]:
    games: list[dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = {
            executor.submit(load_game, item, page_delay): item[0] for item in items
        }
        for index, future in enumerate(as_completed(futures), start=1):
            url = futures[future]
            try:
                game = future.result()
            except RuntimeError as error:
                log(f"  [{index}/{len(items)}] failed {url}: {error}")
                continue
            if game:
                games.append(game)
            if index % 25 == 0 or index == len(items):
                log(
                    f"  parsed {index}/{len(items)} pages "
                    f"({len(games)} with supported hosters)"
                )
    return games


def build_from_games(
    games: list[dict[str, Any]], args: argparse.Namespace
) -> list[dict[str, Any]]:
    cache = load_cache(args.cache)
    resolve_tokens(
        select_primary_tokens(games, all_platforms=args.all_platforms),
        cache,
        args.cache,
        batch_size=args.resolve_batch,
    )

    entries = build_entries(games, cache, all_platforms=args.all_platforms)
    missing = {game["url"] for game in games} - {
        entry["repackLinkSource"] for entry in entries
    }
    if missing:
        log(f"Resolving backup links for {len(missing)} games without a usable link...")
        resolve_tokens(
            select_backup_tokens(
                [game for game in games if game["url"] in missing], cache
            ),
            cache,
            args.cache,
            batch_size=args.resolve_batch,
        )
        entries = build_entries(games, cache, all_platforms=args.all_platforms)

    if args.verify_links:
        return verify_entries(
            entries,
            args.link_cache,
            keep_all_hosters=args.keep_all_hosters,
        )
    return apply_hoster_policy(entries, keep_all_hosters=args.keep_all_hosters)


def merge_entries(*groups: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: set[tuple[str, tuple[str, ...]]] = set()
    merged: list[dict[str, Any]] = []
    for entries in groups:
        for entry in entries:
            key = (str(entry.get("title")), tuple(entry.get("uris") or []))
            if key in seen:
                continue
            seen.add(key)
            merged.append(entry)
    merged.sort(key=lambda entry: str(entry.get("title", "")).casefold())
    return merged


def write_source(entries: list[dict[str, Any]], args: argparse.Namespace) -> int:
    # Keep the final write safe even when entries came from an older source
    # file: drop unsupported or unresolved hoster URLs before validation.
    entries = apply_hoster_policy(entries, keep_all_hosters=True)
    problems = validate(entries)
    if len(entries) < 30 and not args.allow_small:
        for problem in problems:
            log(f"validation: {problem}")
        log("Refusing to write an invalid source.")
        return 1

    source = {"name": SOURCE_NAME, "downloads": entries}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(source, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )

    hosts: dict[str, int] = defaultdict(int)
    for entry in entries:
        for uri in entry["uris"]:
            hosts[downloader_for_url(uri) or "unknown"] += 1

    log("")
    log(f"Wrote {len(entries)} entries to {args.output}")
    log(f"Hosters: {dict(sorted(hosts.items()))}")
    if problems:
        log("Warnings:")
        for problem in problems:
            log(f"  - {problem}")
    return 0


def prune_caches(
    args: argparse.Namespace,
    games: list[dict[str, Any]],
    entries: list[dict[str, Any]],
) -> None:
    valid_tokens = {
        candidate["token"]
        for game in games
        for candidate in game["candidates"]
    }
    cache = load_cache(args.cache)
    tokens = {
        token: url for token, url in cache.items() if token in valid_tokens
    }
    if len(tokens) != len(cache):
        save_cache(args.cache, tokens)
        log(f"Pruned {len(cache) - len(tokens)} token cache entries")

    links = load_link_cache(args.link_cache)
    current_links = {uri for entry in entries for uri in entry["uris"]}
    kept = {url: value for url, value in links.items() if url in current_links}
    if len(kept) != len(links):
        save_link_cache(args.link_cache, kept)
        log(f"Pruned {len(links) - len(kept)} link cache entries")


def run_incremental(
    game_urls: list[tuple[str, str | None]], args: argparse.Namespace
) -> int:
    current = {
        url: normalize_lastmod(lastmod) for url, lastmod in game_urls
    }
    state = load_lastmods(args.state)
    if not state:
        log("No incremental state yet; saving the current sitemap as the baseline.")
        log("The next daily run will pick up changes from that baseline.")
        if not args.dry_run:
            save_lastmods(args.state, current)
        return 0

    pending = [
        (url, lastmod)
        for url, lastmod in game_urls
        if state.get(url) != current[url]
    ]
    log(f"Incremental: {len(pending)} of {len(game_urls)} game pages changed")

    changed = pending
    if args.max_changed and len(pending) > args.max_changed:
        changed = pending[: args.max_changed]
        log(
            f"Capping this run at {args.max_changed} pages; "
            f"{len(pending) - len(changed)} will wait for the next run."
        )

    changed_urls = {url for url, _ in changed}
    if not changed:
        log("Nothing to update")
        if args.dry_run:
            return 0
        existing = [
            entry
            for entry in load_existing_entries(args.output)
            if entry.get("repackLinkSource") in current
        ]
        before = json.dumps(existing, sort_keys=True)
        existing = refresh_fileknot_entries(existing)
        if json.dumps(existing, sort_keys=True) != before:
            code = write_source(existing, args)
            if code != 0:
                return code
        save_lastmods(
            args.state, {url: state.get(url, "") for url in current}
        )
        return 0
    if args.dry_run:
        return 0

    games = parse_games(
        changed, workers=args.workers, page_delay=args.page_delay
    )
    new_entries = build_from_games(games, args)
    existing_all = [
        entry
        for entry in load_existing_entries(args.output)
        if entry.get("repackLinkSource") in current
    ]
    new_sources = {entry.get("repackLinkSource") for entry in new_entries}
    existing = [
        entry
        for entry in existing_all
        if entry.get("repackLinkSource") not in changed_urls
        or entry.get("repackLinkSource") not in new_sources
    ]
    existing = refresh_fileknot_entries(existing)
    entries = merge_entries(existing, new_entries)
    log(
        f"Kept {len(existing)} existing entries; "
        f"built {len(new_entries)} for changed pages"
    )

    code = write_source(entries, args)
    if code == 0:
        next_state = {url: state.get(url, "") for url in current}
        for url, _ in changed:
            next_state[url] = current[url]
        save_lastmods(args.state, next_state)
    return code


def main() -> int:
    args = parse_args()

    if args.check:
        return check_source(args.output)

    if args.incremental and (args.sitemaps or args.limit):
        log("--incremental cannot be combined with --sitemaps or --limit")
        return 2

    log("Discovering game pages...")
    game_urls = discover_game_urls(args.sitemaps, args.limit)
    log(f"Found {len(game_urls)} game pages")

    if args.incremental:
        return run_incremental(game_urls, args)

    games = parse_games(game_urls, workers=args.workers)
    log(f"Parsed {len(games)} games with at least one supported hoster")
    if args.dry_run:
        platforms: dict[str, int] = defaultdict(int)
        hosts: dict[str, int] = defaultdict(int)
        for game in games:
            for candidate in game["candidates"]:
                platforms[candidate["platform"]] += 1
                hosts[candidate["host"]] += 1
        log(f"  platforms: {dict(platforms)}")
        log(f"  hosters: {dict(hosts)}")
        return 0

    entries = build_from_games(games, args)
    # A full rebuild can be rate-limited by the download hoster. Keep entries
    # for pages that could not be rebuilt instead of shrinking the source.
    # Partial runs (--sitemaps/--limit) must never discard entries outside the
    # scanned slice, and must not overwrite or prune the full-run state.
    partial = bool(args.sitemaps or args.limit)
    current_urls = {url for url, _ in game_urls}
    if partial:
        existing = load_existing_entries(args.output)
    else:
        existing = [
            entry
            for entry in load_existing_entries(args.output)
            if entry.get("repackLinkSource") in current_urls
        ]
    existing = refresh_fileknot_entries(existing)
    new_sources = {entry.get("repackLinkSource") for entry in entries}
    existing = [
        entry
        for entry in existing
        if entry.get("repackLinkSource") not in new_sources
    ]
    if existing:
        log(f"Keeping {len(existing)} existing entries that were not rebuilt")
        entries = merge_entries(entries, existing)
    code = write_source(entries, args)
    if code == 0:
        if not partial:
            save_lastmods(
                args.state,
                {url: normalize_lastmod(lastmod) for url, lastmod in game_urls},
            )
        if args.prune_cache and not partial:
            prune_caches(args, games, entries)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
