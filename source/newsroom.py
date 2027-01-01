from __future__ import annotations

import hashlib
import html
import gzip
import http.client
import io
import ipaddress
import math
import socket
import ssl
import zlib
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Optional


BASE_DIR = Path(__file__).resolve().parent
SOURCE_PATH = Path(os.environ.get("NEWSROOM_SOURCES", str(BASE_DIR / "news_sources.json")))
DEFAULT_INTERVAL = int(os.environ.get("NEWSROOM_INTERVAL_SEC", "900"))
MAX_ITEMS_PER_SOURCE = int(os.environ.get("NEWSROOM_MAX_ITEMS", "30"))
GDELT_MIN_INTERVAL = float(os.environ.get("GDELT_MIN_INTERVAL_SEC", "6"))
PUBLISHER_DOMAIN_OVERRIDES = {
    "reuters-world": "reuters.com",
    "ap-world": "apnews.com",
    "afp-world": "afp.com",
}
PUBLISHER_TITLE_SUFFIXES = {
    "reuters-world": " - Reuters",
    "ap-world": " - AP News",
    "afp-world": " - AFP.com",
}
_BACKEND_OVERRIDE = None
_GDELT_LOCK = threading.Lock()
_GDELT_LAST_CALL = 0.0


class NewsroomError(RuntimeError):
    pass


def set_backend(module: Any) -> None:
    global _BACKEND_OVERRIDE
    _BACKEND_OVERRIDE = module


def _backend():
    if _BACKEND_OVERRIDE is not None:
        return _BACKEND_OVERRIDE
    import town_backend

    return town_backend


def _now() -> str:
    return _backend().utcnow()


def _json(value: Any) -> str:
    return json.dumps({} if value is None else value, ensure_ascii=False)


def _safe_json(value: str) -> Any:
    try:
        return json.loads(value or "{}")
    except Exception:
        return {}


def _safe_list(value: str) -> list[Any]:
    parsed = _safe_json(value)
    return parsed if isinstance(parsed, list) else []


def _clean(value: Optional[str]) -> str:
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", value or ""))).strip()


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _parse_date(value: Optional[str]) -> Optional[str]:
    raw = (value or "").strip()
    if not raw:
        return None
    if re.fullmatch(r"\d{14}", raw):
        return datetime.strptime(raw, "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc).isoformat()
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).astimezone(timezone.utc).isoformat()
    except Exception:
        pass
    try:
        return parsedate_to_datetime(raw).astimezone(timezone.utc).isoformat()
    except Exception:
        return None


def _domain(url: str) -> str:
    return urllib.parse.urlparse(url or "").netloc.lower()


FEED_HOSTS = frozenset({
    "api.gdeltproject.org", "api.reliefweb.int", "news.un.org",
    "feeds.bbci.co.uk", "www.theguardian.com", "news.google.com", "www.whitehouse.gov",
})
MAX_FEED_BYTES = 2 * 1024 * 1024
MAX_EXPANDED_BYTES = 8 * 1024 * 1024
MAX_REDIRECTS = 3
MAX_ATTEMPTS = 3
MAX_RETRY_DELAY = 5
MAX_CONFIG_BYTES = 256 * 1024
MAX_SOURCES = 100
RETRY_STATUS_CODES = frozenset({429, 500, 502, 503, 504})


def ingest_enabled() -> bool:
    return os.environ.get("NEWSROOM_AUTO_INGEST", "0") == "1"


def _validate_feed_url(url: str) -> urllib.parse.SplitResult:
    # Exact approved hosts only, no embedded credentials, local IPs or alternate ports.
    if (not isinstance(url, str) or not 1 <= len(url) <= 4096
            or any(ord(c) <= 32 or ord(c) >= 127 or c == "\\" for c in url)):
        raise NewsroomError("invalid feed URL")
    try:
        parsed = urllib.parse.urlsplit(url)
        if (parsed.scheme != "https" or parsed.hostname not in FEED_HOSTS
                or parsed.username is not None or parsed.password is not None
                or parsed.port not in {None, 443} or parsed.fragment
                or parsed.netloc not in {parsed.hostname, parsed.hostname + ":443"}):
            raise NewsroomError("feed URL outside approved HTTPS host allowlist")
        return parsed
    except ValueError:
        raise NewsroomError("invalid feed URL") from None


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """TLS to checked sockaddr; certificate and SNI remain original host."""
    def __init__(self, host, address, timeout):
        super().__init__(host, port=443, timeout=timeout, context=ssl.create_default_context())
        self._address = address

    def connect(self):
        family, socktype, proto, sockaddr = self._address
        raw = socket.socket(family, socktype, proto)
        try:
            raw.settimeout(self.timeout)
            raw.connect(sockaddr)
            self.sock = self._context.wrap_socket(raw, server_hostname=self.host)
        except BaseException:
            raw.close()
            raise


def _feed_connection(parsed, timeout):
    host = parsed.hostname
    if host not in FEED_HOSTS:
        raise NewsroomError("invalid feed host")
    try:
        records = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
        addresses = []
        for family, socktype, proto, _, sockaddr in records:
            if family not in {socket.AF_INET, socket.AF_INET6} or socktype != socket.SOCK_STREAM:
                raise NewsroomError("invalid feed DNS response")
            ip = ipaddress.ip_address(sockaddr[0])
            if (not ip.is_global or ip.is_multicast or ip.is_loopback or ip.is_link_local
                    or ip.is_reserved or (ip.version == 6 and (
                        ip.ipv4_mapped is not None or ip.sixtofour is not None or ip.teredo is not None
                        or ip in ipaddress.ip_network("64:ff9b::/96") or ip in ipaddress.ip_network("64:ff9b:1::/48")))):
                raise NewsroomError("non-public feed address")
            addresses.append((family, socktype, proto, sockaddr))
    except (OSError, ValueError, IndexError, TypeError):
        raise NewsroomError("feed DNS validation failed") from None
    if not addresses:
        raise NewsroomError("feed DNS returned no public address")
    return _PinnedHTTPSConnection(host, addresses[0], timeout)


class _RetryFeed(NewsroomError):
    def __init__(self, delay):
        super().__init__("transient feed HTTP error")
        self.delay = delay


def _read_feed(response, deadline):
    length = response.getheader("Content-Length")
    if length is not None:
        try:
            if not length.isascii() or not length.isdecimal() or int(length) > MAX_FEED_BYTES:
                raise ValueError
        except (AttributeError, ValueError):
            raise NewsroomError("feed content length exceeds limit") from None
    if length is not None and response.getheader("Transfer-Encoding"):
        raise NewsroomError("ambiguous feed framing")
    encoding = (response.getheader("Content-Encoding", "") or "").strip().lower()
    if encoding not in {"", "identity", "gzip"}:
        raise NewsroomError("unsupported feed content encoding")
    chunks = bytearray()
    while True:
        if time.monotonic() >= deadline:
            raise NewsroomError("feed response timed out")
        chunk = response.read1(min(65536, MAX_FEED_BYTES + 1 - len(chunks)))
        if not chunk:
            break
        chunks.extend(chunk)
        if len(chunks) > MAX_FEED_BYTES:
            raise NewsroomError("feed response exceeds size limit")
    if length is not None and len(chunks) != int(length):
        raise NewsroomError("incomplete feed response")
    body = bytes(chunks)
    if encoding == "gzip" or body[:2] == b"\x1f\x8b":
        try:
            with gzip.GzipFile(fileobj=io.BytesIO(body)) as zipped:
                body = zipped.read(MAX_EXPANDED_BYTES + 1)
        except (OSError, EOFError, zlib.error):
            raise NewsroomError("invalid gzip feed body") from None
    if len(body) > MAX_EXPANDED_BYTES:
        raise NewsroomError("expanded feed exceeds size limit")
    return body


def _get(url: str, timeout: int = 20, attempts: int = 2) -> bytes:
    if not ingest_enabled():
        raise NewsroomError("news ingestion disabled")
    _validate_feed_url(url)
    timeout = max(1, min(30, int(timeout)))
    attempts = max(1, min(MAX_ATTEMPTS, int(attempts)))
    headers = {
        "User-Agent": "ASG-Reader/1.0",
        "Accept": "application/rss+xml, application/atom+xml, application/xml;q=0.9, text/xml;q=0.9, application/json;q=0.8",
        "Accept-Encoding": "identity",
    }
    for attempt in range(attempts):
        target = url
        deadline = time.monotonic() + timeout
        try:
            for redirect in range(MAX_REDIRECTS + 1):
                if not ingest_enabled():
                    raise NewsroomError("news ingestion disabled")
                parsed = _validate_feed_url(target)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise NewsroomError("feed request timed out")
                connection = _feed_connection(parsed, remaining)
                try:
                    if time.monotonic() >= deadline:
                        raise NewsroomError("feed request timed out")
                    path = parsed.path or "/"
                    if parsed.query:
                        path += "?" + parsed.query
                    connection.request("GET", path, headers=headers)
                    response = connection.getresponse()
                    try:
                        if response.status in {301, 302, 303, 307, 308}:
                            location = response.getheader("Location")
                            if (not isinstance(location, str) or not location or len(location) > 4096
                                    or any(ord(c) <= 32 or ord(c) >= 127 or c == "\\" for c in location)
                                    or redirect >= MAX_REDIRECTS):
                                raise NewsroomError("invalid or excessive feed redirects")
                            _validate_feed_url(urllib.parse.urljoin(target, location))
                            target = urllib.parse.urljoin(target, location)
                            continue
                        if response.status in RETRY_STATUS_CODES:
                            try:
                                delay = float(response.getheader("Retry-After", "2"))
                                if not math.isfinite(delay):
                                    delay = MAX_RETRY_DELAY
                            except (TypeError, ValueError):
                                delay = 2.0
                            raise _RetryFeed(max(0, min(delay, MAX_RETRY_DELAY)))
                        if response.status != 200:
                            raise NewsroomError("unexpected feed HTTP status")
                        return _read_feed(response, deadline)
                    finally:
                        response.close()
                finally:
                    connection.close()
        except _RetryFeed as exc:
            if attempt + 1 >= attempts:
                raise NewsroomError("feed retry limit reached") from None
            time.sleep(exc.delay)
        except (OSError, http.client.HTTPException):
            if attempt + 1 >= attempts:
                raise NewsroomError("feed request failed") from None
            time.sleep(min(2, MAX_RETRY_DELAY))
    raise NewsroomError("feed retry limit reached")


def _get_json(url: str, timeout: int = 20, attempts: int = 2) -> Any:
    return json.loads(_get(url, timeout, attempts).decode("utf-8", errors="replace"))


def _get_gdelt_json(url: str) -> Any:
    global _GDELT_LAST_CALL
    with _GDELT_LOCK:
        wait = GDELT_MIN_INTERVAL - (time.monotonic() - _GDELT_LAST_CALL)
        if wait > 0:
            time.sleep(wait)
        try:
            return _get_json(url, attempts=2)
        finally:
            _GDELT_LAST_CALL = time.monotonic()


def default_sources() -> list[dict[str, Any]]:
    return [
        {
            "id": "gdelt-war",
            "name": "GDELT - Ukraine / Russia",
            "kind": "gdelt",
            "tier": "lead",
            "query": "(Ukraine OR Russia OR NATO) (war OR military OR strike OR ceasefire OR sanctions)",
            "scope": "international",
            "poll_minutes": 15,
            "active": True,
            "licence_note": "GDELT discovery lead; article rights remain with original publishers.",
        },
        {
            "id": "reliefweb-ukraine",
            "name": "ReliefWeb - Ukraine",
            "kind": "reliefweb",
            "tier": "primary",
            "query": "Ukraine",
            "scope": "international",
            "poll_minutes": 15,
            "active": False,
            "licence_note": "Disabled: ReliefWeb v2 now requires a pre-approved appname; enable after registration.",
        },
        {
            "id": "un-news",
            "name": "UN News",
            "kind": "rss",
            "tier": "primary",
            "url": "https://news.un.org/feed/subscribe/en/news/all/rss.xml",
            "scope": "international",
            "poll_minutes": 10,
            "active": True,
            "licence_note": "Official UN News feed; link and attribute.",
        },
        {
            "id": "un-news-humanitarian",
            "name": "UN News - Humanitarian Aid",
            "kind": "rss",
            "tier": "primary",
            "url": "https://news.un.org/feed/subscribe/en/news/topic/humanitarian-aid/feed/rss.xml",
            "scope": "international",
            "poll_minutes": 10,
            "active": True,
            "licence_note": "Official UN News topic feed; link and attribute.",
        },
        {
            "id": "bbc-world",
            "name": "BBC World",
            "kind": "rss",
            "tier": "independent",
            "url": "https://feeds.bbci.co.uk/news/world/rss.xml",
            "scope": "international",
            "poll_minutes": 5,
            "active": True,
            "licence_note": "BBC News RSS; link and attribute. Do not republish full article text.",
        },
        {
            "id": "guardian-world",
            "name": "The Guardian World",
            "kind": "rss",
            "tier": "independent",
            "url": "https://www.theguardian.com/world/rss",
            "scope": "international",
            "poll_minutes": 5,
            "active": True,
            "licence_note": "Guardian RSS; link and attribute. Do not republish full article text.",
        },
        {
            "id": "reuters-world",
            "name": "Reuters World",
            "kind": "rss",
            "tier": "independent",
            "url": "https://news.google.com/rss/search?q=site%3Areuters.com%20when%3A2d&hl=en-US&gl=US&ceid=US%3Aen",
            "scope": "international",
            "poll_minutes": 5,
            "active": True,
            "licence_note": "Google News discovery feed; headline and link only. Article rights remain with Reuters. Do not republish full article text.",
        },
        {
            "id": "ap-world",
            "name": "Associated Press World",
            "kind": "rss",
            "tier": "independent",
            "url": "https://news.google.com/rss/search?q=site%3Aapnews.com%20when%3A2d&hl=en-US&gl=US&ceid=US%3Aen",
            "scope": "international",
            "poll_minutes": 5,
            "active": True,
            "licence_note": "Google News discovery feed; headline and link only. Article rights remain with AP. Do not republish full article text.",
        },
        {
            "id": "afp-world",
            "name": "AFP World",
            "kind": "rss",
            "tier": "independent",
            "url": "https://news.google.com/rss/search?q=site%3Aafp.com%20when%3A2d&hl=en-US&gl=US&ceid=US%3Aen",
            "scope": "international",
            "poll_minutes": 5,
            "active": True,
            "licence_note": "Google News discovery feed; headline and link only. Article rights remain with AFP. Do not republish full article text.",
        },
        {
            "id": "white-house",
            "name": "The White House",
            "kind": "rss",
            "tier": "primary",
            "url": "https://www.whitehouse.gov/briefings-statements/feed/",
            "scope": "national",
            "poll_minutes": 10,
            "active": True,
            "licence_note": "Official U.S. government feed.",
        },
    ]


def load_source_config() -> list[dict[str, Any]]:
    if not SOURCE_PATH.is_file():
        if "NEWSROOM_SOURCES" not in os.environ and os.environ.get("NEWSROOM_USE_DEFAULT_FEEDS", "0") == "1":
            return default_sources()
        return []
    try:
        with SOURCE_PATH.open("rb") as stream:
            raw = stream.read(MAX_CONFIG_BYTES + 1)
        if len(raw) > MAX_CONFIG_BYTES:
            raise ValueError
        data = json.loads(raw.decode("utf-8"))
        rows = data if isinstance(data, list) else data.get("sources") if isinstance(data, dict) else None
        if not isinstance(rows, list) or len(rows) > MAX_SOURCES:
            raise ValueError
        clean_rows = []
        seen = set()
        for row in rows:
            if not isinstance(row, dict):
                raise ValueError
            ident, name, kind = row.get("id"), row.get("name"), row.get("kind")
            if (not isinstance(ident, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", ident)
                    or ident in seen or not isinstance(name, str) or not name.strip() or len(name) > 200
                    or kind not in {"rss", "gdelt", "reliefweb"}):
                raise ValueError
            active = row.get("active", False)
            poll = row.get("poll_minutes", 15)
            if type(active) is not bool or type(poll) is not int or not 1 <= poll <= 1440:
                raise ValueError
            if kind == "rss":
                _validate_feed_url(row.get("url"))
            else:
                query = row.get("query", "")
                if not isinstance(query, str) or len(query) > 1000:
                    raise ValueError
            tier = row.get("tier", "lead")
            if tier not in {"lead", "primary", "independent"}:
                raise ValueError
            for key in ("scope", "licence_note"):
                if key in row and (not isinstance(row[key], str) or len(row[key]) > 1000):
                    raise ValueError
            seen.add(ident)
            clean_rows.append({**row, "active": active, "poll_minutes": poll})
        return clean_rows
    except (OSError, UnicodeError, ValueError, TypeError, NewsroomError):
        raise NewsroomError("invalid feed configuration; ingestion held") from None


def ensure_schema() -> None:
    backend = _backend()
    with backend.db() as conn:
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS news_sources (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            kind TEXT NOT NULL,
            tier TEXT NOT NULL DEFAULT 'lead',
            url TEXT,
            query TEXT,
            scope TEXT NOT NULL DEFAULT 'unknown',
            poll_minutes INTEGER NOT NULL DEFAULT 15,
            active INTEGER NOT NULL DEFAULT 1,
            licence_note TEXT,
            last_checked_at TEXT,
            last_error TEXT,
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS news_items (
            id TEXT PRIMARY KEY,
            source_id TEXT NOT NULL,
            title TEXT NOT NULL,
            summary TEXT,
            url TEXT,
            published_at TEXT,
            fetched_at TEXT NOT NULL,
            content_hash TEXT NOT NULL UNIQUE,
            domain TEXT,
            language TEXT,
            scope TEXT NOT NULL DEFAULT 'unknown',
            topics_json TEXT NOT NULL DEFAULT '[]',
            event_id TEXT,
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS news_events (
            id TEXT PRIMARY KEY,
            canonical_title TEXT NOT NULL,
            canonical_url TEXT,
            first_seen TEXT NOT NULL,
            last_updated TEXT NOT NULL,
            scope TEXT NOT NULL DEFAULT 'unknown',
            topics_json TEXT NOT NULL DEFAULT '[]',
            actors_json TEXT NOT NULL DEFAULT '[]',
            locations_json TEXT NOT NULL DEFAULT '[]',
            source_count INTEGER NOT NULL DEFAULT 0,
            independent_source_count INTEGER NOT NULL DEFAULT 0,
            primary_source_count INTEGER NOT NULL DEFAULT 0,
            lead_source_count INTEGER NOT NULL DEFAULT 0,
            confidence REAL NOT NULL DEFAULT 0,
            risk_flags_json TEXT NOT NULL DEFAULT '[]',
            status TEXT NOT NULL DEFAULT 'developing',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS news_ingest_runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            started_at TEXT NOT NULL,
            finished_at TEXT,
            source_count INTEGER NOT NULL DEFAULT 0,
            fetched_count INTEGER NOT NULL DEFAULT 0,
            inserted_count INTEGER NOT NULL DEFAULT 0,
            error_count INTEGER NOT NULL DEFAULT 0,
            errors_json TEXT NOT NULL DEFAULT '[]'
        );
        CREATE TABLE IF NOT EXISTS news_decisions (
            event_id TEXT PRIMARY KEY,
            decision TEXT NOT NULL,
            notes TEXT NOT NULL DEFAULT '',
            decided_at TEXT NOT NULL,
            queue_status TEXT NOT NULL DEFAULT 'not_queued',
            queued_event_id TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_news_items_event ON news_items(event_id, published_at);
        CREATE INDEX IF NOT EXISTS idx_news_events_updated ON news_events(last_updated, scope);
        """)
        event_columns = {row["name"] for row in conn.execute("PRAGMA table_info(news_events)").fetchall()}
        if "primary_source_count" not in event_columns:
            conn.execute("ALTER TABLE news_events ADD COLUMN primary_source_count INTEGER NOT NULL DEFAULT 0")
    sync_sources()


def sync_sources() -> list[dict[str, Any]]:
    sources = load_source_config()
    backend = _backend()
    now = _now()
    with backend.db() as conn:
        conn.execute("UPDATE news_sources SET active=0")  # absent definitions must never remain active
        for source in sources:
            if not source.get("id") or not source.get("name") or not source.get("kind"):
                continue
            conn.execute(
                """INSERT INTO news_sources(id,name,kind,tier,url,query,scope,poll_minutes,active,licence_note,created_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(id) DO UPDATE SET
                   name=excluded.name,kind=excluded.kind,tier=excluded.tier,url=excluded.url,query=excluded.query,
                   scope=excluded.scope,poll_minutes=excluded.poll_minutes,active=excluded.active,licence_note=excluded.licence_note""",
                (
                    source["id"], source["name"], source["kind"], source.get("tier", "lead"),
                    source.get("url"), source.get("query"), source.get("scope", "unknown"),
                    int(source.get("poll_minutes", 15)), 1 if source.get("active", False) else 0,
                    source.get("licence_note", ""), now,
                ),
            )
        for source_id, domain in PUBLISHER_DOMAIN_OVERRIDES.items():
            conn.execute("UPDATE news_items SET domain=? WHERE source_id=?", (domain, source_id))
            suffix = PUBLISHER_TITLE_SUFFIXES.get(source_id)
            if suffix:
                rows = conn.execute("SELECT id,title FROM news_items WHERE source_id=? AND title LIKE ?", (source_id, "%" + suffix)).fetchall()
                for row in rows:
                    cleaned = row["title"][: -len(suffix)].rstrip()
                    conn.execute("UPDATE news_items SET title=? WHERE id=?", (cleaned, row["id"]))
    return sources


def source_rows(active_only: bool = True) -> list[dict[str, Any]]:
    backend = _backend()
    where = " WHERE active=1" if active_only else ""
    with backend.db() as conn:
        rows = conn.execute(f"SELECT * FROM news_sources{where} ORDER BY name").fetchall()
    return [dict(row) for row in rows]


def source_is_due(source: dict[str, Any], reference: datetime | None = None) -> bool:
    poll_minutes = max(1, int(source.get("poll_minutes", 15)))
    last_checked = source.get("last_checked_at")
    if not last_checked:
        return True
    try:
        checked_at = datetime.fromisoformat(str(last_checked).replace("Z", "+00:00"))
    except Exception:
        return True
    active_time = reference or datetime.now(timezone.utc)
    return (active_time - checked_at.astimezone(timezone.utc)).total_seconds() >= poll_minutes * 60


def due_source_rows(reference: datetime | None = None) -> list[dict[str, Any]]:
    return [source for source in source_rows(active_only=True) if source_is_due(source, reference)]


def _source_dict(source: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": source.get("id"),
        "name": source.get("name"),
        "kind": source.get("kind"),
        "tier": source.get("tier", "lead"),
        "url": source.get("url"),
        "query": source.get("query"),
        "scope": source.get("scope", "unknown"),
    }


def fetch_gdelt(source: dict[str, Any], limit: int = MAX_ITEMS_PER_SOURCE) -> list[dict[str, Any]]:
    params = urllib.parse.urlencode({
        "query": source.get("query", ""),
        "mode": "artlist",
        "maxrecords": str(limit),
        "format": "json",
        "sort": "datedesc",
    })
    data = _get_gdelt_json("https://api.gdeltproject.org/api/v2/doc/doc?" + params)
    items = []
    for article in data.get("articles", []) or []:
        title = _clean(article.get("title"))
        url = article.get("url") or article.get("url_mobile")
        if not title or not url:
            continue
        items.append(make_item(source, title, url, article.get("seendate"), "", article.get("domain") or _domain(url)))
    return items


def fetch_reliefweb(source: dict[str, Any], limit: int = MAX_ITEMS_PER_SOURCE) -> list[dict[str, Any]]:
    params = [
        ("appname", "ai-town-newsroom"),
        ("limit", str(limit)),
        ("query[value]", source.get("query", "Ukraine")),
    ]
    for field in ("title", "url", "date.created", "source.shortname", "source.name", "body"):
        params.append(("fields[include][]", field))
    data = _get_json("https://api.reliefweb.int/v2/reports?" + urllib.parse.urlencode(params))
    items = []
    for row in data.get("data", []) or []:
        fields = row.get("fields", {}) or {}
        title = _clean(fields.get("title"))
        url = fields.get("url")
        if not title or not url:
            continue
        date_data = fields.get("date") or {}
        source_data = fields.get("source") or {}
        published = date_data.get("created") if isinstance(date_data, dict) else None
        summary = _clean(fields.get("body"))[:1400]
        publisher_domain = PUBLISHER_DOMAIN_OVERRIDES.get(source.get("id"), _domain(url))
        items.append(make_item(source, title, url, published, summary, publisher_domain))
    return items


def _xml_text(node: ET.Element, names: set[str]) -> str:
    for child in node.iter():
        tag = str(child.tag).split("}")[-1].lower()
        if tag in names and child.text:
            return _clean(child.text)
    return ""


def _xml_link(node: ET.Element) -> str:
    for child in node.iter():
        tag = str(child.tag).split("}")[-1].lower()
        if tag == "link":
            href = child.attrib.get("href")
            if href:
                return href
            if child.text:
                return child.text.strip()
    return ""


def fetch_rss(source: dict[str, Any], limit: int = MAX_ITEMS_PER_SOURCE) -> list[dict[str, Any]]:
    try:
        xml_text = _get(source.get("url", ""), attempts=2).decode("utf-8-sig")
    except UnicodeError:
        raise NewsroomError("unsupported feed XML encoding") from None
    if "\x00" in xml_text or re.search(r"<!\s*(?:DOCTYPE|ENTITY)\b", xml_text, re.I):
        raise NewsroomError("unsupported feed XML declaration")
    root = ET.fromstring(xml_text)
    items = []
    for node in root.iter():
        if str(node.tag).split("}")[-1].lower() not in {"item", "entry"}:
            continue
        title = _xml_text(node, {"title"})
        url = _xml_link(node)
        if not title or not url:
            continue
        suffix = PUBLISHER_TITLE_SUFFIXES.get(source.get("id"))
        if suffix and title.endswith(suffix):
            title = title[: -len(suffix)].rstrip()
        summary = _xml_text(node, {"description", "summary", "content"})[:1400]
        published = _xml_text(node, {"pubdate", "published", "updated", "date"})
        publisher_domain = PUBLISHER_DOMAIN_OVERRIDES.get(source.get("id"), _domain(url))
        items.append(make_item(source, title, url, published, summary, publisher_domain))
        if len(items) >= limit:
            break
    return items


def fetch_source(source: dict[str, Any], limit: int = MAX_ITEMS_PER_SOURCE) -> list[dict[str, Any]]:
    kind = source.get("kind")
    if kind == "gdelt":
        return fetch_gdelt(source, limit)
    if kind == "reliefweb":
        return fetch_reliefweb(source, limit)
    if kind == "rss":
        return fetch_rss(source, limit)
    raise NewsroomError(f"unsupported news source kind: {kind}")


STOPWORDS = {
    "the", "a", "an", "and", "or", "but", "to", "of", "in", "on", "for", "from", "with", "as", "at",
    "by", "is", "are", "was", "were", "be", "been", "being", "it", "its", "this", "that", "these",
    "those", "after", "before", "over", "under", "into", "about", "says", "said", "new", "will",
}

CLUSTER_STOPWORDS = STOPWORDS | {
    "according", "also", "amid", "could", "first", "from", "has", "have", "how", "latest", "live",
    "may", "more", "news", "one", "over", "reports", "report", "several", "says", "show", "shows",
    "than", "their", "there", "through", "two", "what", "when", "where", "who", "why", "year", "years",
}

ENTITY_STOPWORDS = {
    "a", "an", "and", "breaking", "children", "council", "first", "for", "how", "in", "lady", "live",
    "news", "of", "on", "president", "presidential", "security", "the", "this", "united", "update",
    "updates", "us", "usa", "un", "world", "why",
}

LOW_VALUE_PATTERNS = (
    re.compile(r"^presidential message\b", re.IGNORECASE),
    re.compile(r"^congressional bills?\b", re.IGNORECASE),
    re.compile(r"^first lady .*\b(announces|celebrates|champions|highlights|hosts|launches|visits|welcomes)\b", re.IGNORECASE),
    re.compile(r"^readout of\b", re.IGNORECASE),
)


def is_low_value_title(title: str) -> bool:
    return any(pattern.search((title or "").strip()) for pattern in LOW_VALUE_PATTERNS)


def _stem(word: str) -> str:
    if len(word) > 4 and word.endswith("ies"):
        return word[:-3] + "y"
    if len(word) > 3 and word.endswith("s") and not word.endswith(("ss", "us", "is")):
        return word[:-1]
    return word


def tokens(text: str) -> set[str]:
    return {
        word for word in re.findall(r"[^\W_]{3,}", (text or "").lower(), flags=re.UNICODE)
        if word not in STOPWORDS
    }


def cluster_tokens(text: str) -> set[str]:
    return {
        _stem(word) for word in re.findall(r"[^\W_]{3,}", (text or "").lower(), flags=re.UNICODE)
        if word not in CLUSTER_STOPWORDS
    }


def entity_tokens(text: str) -> set[str]:
    return {
        word.lower().strip(".'’-")
        for word in re.findall(r"(?<![\w-])([A-ZÀ-ÖØ-Þ][\w'’.-]{2,})", text or "", flags=re.UNICODE)
        if word.lower().strip(".'’-") not in ENTITY_STOPWORDS
    }


def similarity(left: str, right: str) -> float:
    a, b = cluster_tokens(left), cluster_tokens(right)
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def story_score(left: str, right: str) -> float:
    a, b = cluster_tokens(left), cluster_tokens(right)
    if not a or not b:
        return 0.0
    shared = a & b
    entities = entity_tokens(left) & entity_tokens(right)
    jaccard = len(shared) / len(a | b)
    if jaccard >= 0.60:
        return 1.0 + jaccard
    if jaccard >= 0.42:
        return 0.9 + jaccard
    if len(shared) >= 3 and entities and jaccard >= 0.15:
        return 0.7 + jaccard
    if len(shared) >= 4 and jaccard >= 0.16:
        return 0.6 + jaccard
    return 0.0


def _hours_apart(left: Optional[str], right: Optional[str]) -> float:
    left_value = _parse_date(left)
    right_value = _parse_date(right)
    if not left_value or not right_value:
        return 0.0
    try:
        left_dt = datetime.fromisoformat(left_value)
        right_dt = datetime.fromisoformat(right_value)
        return abs((left_dt - right_dt).total_seconds()) / 3600.0
    except Exception:
        return 0.0


INTERNATIONAL = {
    "ukraine", "russia", "nato", "european", "union", "united", "nations", "israel", "gaza", "iran",
    "china", "taiwan", "syria", "sudan", "africa", "europe", "asia", "middle", "east", "border",
    "diplomacy", "sanctions", "foreign", "ceasefire", "international",
}
NATIONAL = {
    "president", "prime", "minister", "parliament", "congress", "senate", "election", "national",
    "military", "army", "defense", "defence", "government", "policy", "court", "federal", "state",
}
LOCAL = {
    "county", "city", "town", "village", "mayor", "sheriff", "school", "board", "local", "traffic",
    "weather", "fire", "police", "community", "neighborhood",
}
TOPIC_WORDS = {
    "war": {"war", "military", "missile", "drone", "strike", "defense", "defence", "offensive", "ceasefire", "troops", "weapon", "frontline"},
    "politics": {"election", "president", "minister", "parliament", "congress", "senate", "government", "policy", "diplomacy", "sanctions", "court", "vote"},
    "economy": {"economy", "budget", "loan", "inflation", "trade", "energy", "finance", "contract", "aid", "tariff"},
    "humanitarian": {"civilian", "refugee", "humanitarian", "hospital", "food", "water", "shelter", "casualty", "casualties"},
}


def classify_scope(text: str, default: str = "unknown") -> str:
    words = tokens(text)
    if words & INTERNATIONAL:
        return "international"
    if words & NATIONAL:
        return "national"
    if words & LOCAL:
        return "local"
    return default


def classify_topics(text: str) -> list[str]:
    words = tokens(text)
    return [name for name, vocab in TOPIC_WORDS.items() if words & vocab]


def make_item(source: dict[str, Any], title: str, url: str, published_at: Optional[str], summary: str, domain: Optional[str]) -> dict[str, Any]:
    source = _source_dict(source)
    published = _parse_date(published_at)
    text = f"{title} {summary}"
    return {
        "source_id": source["id"],
        "source_name": source["name"],
        "source_tier": source["tier"],
        "title": _clean(title),
        "summary": _clean(summary),
        "url": url.strip(),
        "domain": (domain or _domain(url)).lower(),
        "published_at": published,
        "fetched_at": _now(),
        "scope": classify_scope(text, source.get("scope", "unknown")),
        "topics": classify_topics(text),
        "content_hash": _hash(f"{source['id']}|{url}|{_clean(title)}"),
    }


def ingest_source_items(source: dict[str, Any], items: list[dict[str, Any]]) -> int:
    backend = _backend()
    now = _now()
    inserted = 0
    with backend.db() as conn:
        for item in items:
            if not item.get("title") or not item.get("url"):
                continue
            if is_low_value_title(item["title"]):
                continue
            item_id = "news-" + item["content_hash"][:20]
            cursor = conn.execute(
                """INSERT OR IGNORE INTO news_items(
                   id,source_id,title,summary,url,published_at,fetched_at,content_hash,domain,language,scope,topics_json,created_at
                   ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    item_id, source["id"], item["title"], item.get("summary", ""), item["url"],
                    item.get("published_at"), item.get("fetched_at") or now, item["content_hash"],
                    item.get("domain"), item.get("language", "en"), item.get("scope", "unknown"),
                    _json(item.get("topics", [])), now,
                ),
            )
            inserted += cursor.rowcount
    return inserted


def _active_sources_map() -> dict[str, dict[str, Any]]:
    return {row["id"]: row for row in source_rows(active_only=False)}


def _publisher_key(item: dict[str, Any]) -> str:
    return (item.get("domain") or item.get("source_id") or "").lower()


def _risk_flags(
    text: str,
    source_count: int,
    independent_count: int,
    primary_count: int,
    lead_count: int,
) -> list[str]:
    words = tokens(text)
    flags = []
    if source_count < 2:
        flags.append("single_source")
    if independent_count == 0 and primary_count == 0 and lead_count > 0:
        flags.append("lead_only")
    if independent_count == 0 and primary_count > 0:
        flags.append("primary_only")
    if independent_count == 0:
        flags.append("independent_missing")
    if words & {"killed", "dead", "death", "deaths", "injured", "casualty", "casualties"}:
        flags.append("casualty_claim")
    if words & {"claims", "accuses", "accused", "blames", "denies", "unverified"}:
        flags.append("attribution_conflict")
    if words & {"captured", "controls", "seized", "retaken", "occupies", "occupation"}:
        flags.append("territorial_control")
    if words & {"coordinates", "targets", "troop", "troops", "airstrike", "missile", "drone", "offensive", "strike"}:
        flags.append("operational_detail")
    if words & {"graphic", "bodies", "execution", "corpses", "massacre"}:
        flags.append("graphic_media")
    if words & {"child", "children", "minor", "minors"}:
        flags.append("minors")
    return flags


def _event_scope(items: list[dict[str, Any]]) -> str:
    rank = {"unknown": 0, "local": 1, "national": 2, "international": 3}
    return max((item.get("scope") or "unknown" for item in items), key=lambda value: rank.get(value, 0))


def _event_title_map(conn) -> dict[str, list[str]]:
    titles: dict[str, list[str]] = {}
    rows = conn.execute(
        "SELECT event_id,title FROM news_items WHERE event_id IS NOT NULL ORDER BY COALESCE(published_at,fetched_at)"
    ).fetchall()
    for row in rows:
        titles.setdefault(row["event_id"], []).append(row["title"])
    return titles


def prune_low_value_items() -> int:
    backend = _backend()
    removed = 0
    touched_events = set()
    with backend.db() as conn:
        rows = conn.execute("SELECT id,title,event_id FROM news_items").fetchall()
        for row in rows:
            if not is_low_value_title(row["title"]):
                continue
            conn.execute("DELETE FROM news_items WHERE id=?", (row["id"],))
            if row["event_id"]:
                touched_events.add(row["event_id"])
            removed += 1
        for event_id in touched_events:
            count = conn.execute("SELECT COUNT(*) AS n FROM news_items WHERE event_id=?", (event_id,)).fetchone()["n"]
            if count:
                _refresh_event(conn, event_id)
            else:
                conn.execute("DELETE FROM news_events WHERE id=?", (event_id,))
    return removed


def _refresh_event(conn, event_id: str) -> None:
    rows = conn.execute(
        """SELECT i.*, s.tier AS source_tier FROM news_items i
           JOIN news_sources s ON s.id=i.source_id WHERE i.event_id=? ORDER BY COALESCE(i.published_at,i.fetched_at)""",
        (event_id,),
    ).fetchall()
    if not rows:
        return
    items = [dict(row) for row in rows]
    source_publishers = {_publisher_key(item) for item in items if _publisher_key(item)}
    independent = {
        _publisher_key(item) for item in items
        if item.get("source_tier") == "independent" and _publisher_key(item)
    }
    primary = {
        _publisher_key(item) for item in items
        if item.get("source_tier") in {"primary", "analysis"} and _publisher_key(item)
    }
    leads = {
        _publisher_key(item) for item in items
        if item.get("source_tier") == "lead" and _publisher_key(item)
    }
    text = " ".join(f"{item.get('title','')} {item.get('summary','')}" for item in items)
    first_seen = min((item.get("published_at") or item.get("fetched_at") for item in items), default=None)
    last_updated = max((item.get("published_at") or item.get("fetched_at") for item in items), default=None)
    topics = sorted({topic for item in items for topic in _safe_json(item.get("topics_json", "[]"))})
    flags = _risk_flags(text, len(source_publishers), len(independent), len(primary), len(leads))
    if len(independent) >= 2:
        status = "corroborated"
    elif primary and not independent:
        status = "primary_only"
    else:
        status = "developing"
    confidence = min(1.0, 0.10 + len(independent) * 0.25 + len(primary) * 0.15 + len(leads) * 0.04)
    conn.execute(
        """UPDATE news_events SET scope=?,topics_json=?,source_count=?,independent_source_count=?,primary_source_count=?,lead_source_count=?,
           confidence=?,risk_flags_json=?,status=?,first_seen=?,last_updated=?,updated_at=? WHERE id=?""",
        (
            _event_scope(items), _json(topics), len(source_publishers), len(independent), len(primary), len(leads), confidence,
            _json(flags), status, first_seen, last_updated, _now(), event_id,
        ),
    )


def cluster_unassigned() -> int:
    backend = _backend()
    now = _now()
    created = 0
    with backend.db() as conn:
        rows = conn.execute(
            "SELECT * FROM news_items WHERE event_id IS NULL ORDER BY COALESCE(published_at,fetched_at), created_at"
        ).fetchall()
        events = conn.execute("SELECT * FROM news_events ORDER BY last_updated DESC LIMIT 250").fetchall()
        event_list = [dict(row) for row in events]
        event_titles = _event_title_map(conn)
        for row in rows:
            item = dict(row)
            best = None
            best_score = 0.0
            item_time = item.get("published_at") or item.get("fetched_at")
            for event in event_list:
                if _hours_apart(item_time, event.get("last_updated")) > 72:
                    continue
                titles = event_titles.get(event["id"]) or [event["canonical_title"]]
                score = max((story_score(item["title"], title) for title in titles), default=0.0)
                if score > best_score:
                    best, best_score = event, score
            if best and best_score > 0:
                assigned_id = best["id"]
                conn.execute("UPDATE news_items SET event_id=? WHERE id=?", (assigned_id, item["id"]))
                event_titles.setdefault(assigned_id, []).append(item["title"])
                if item_time and (not best.get("last_updated") or item_time > best["last_updated"]):
                    best["last_updated"] = item_time
            else:
                assigned_id = "event-" + item["content_hash"][:20]
                conn.execute(
                    """INSERT OR IGNORE INTO news_events(
                       id,canonical_title,canonical_url,first_seen,last_updated,scope,topics_json,actors_json,locations_json,
                       source_count,independent_source_count,lead_source_count,confidence,risk_flags_json,status,created_at,updated_at
                       ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        assigned_id, item["title"], item["url"], item.get("published_at") or now, item.get("published_at") or now,
                        item.get("scope", "unknown"), item.get("topics_json", "[]"), "[]", "[]", 0, 0, 0, 0.0,
                        "[]", "developing", now, now,
                    ),
                )
                conn.execute("UPDATE news_items SET event_id=? WHERE id=?", (assigned_id, item["id"]))
                event_list.append({
                    "id": assigned_id, "canonical_title": item["title"], "last_updated": item.get("published_at") or now,
                    "first_seen": item.get("published_at") or now, "scope": item.get("scope", "unknown"),
                })
                event_titles[assigned_id] = [item["title"]]
                created += 1
            _refresh_event(conn, assigned_id)
        for event in event_list:
            _refresh_event(conn, event["id"])
    return created


def merge_similar_events(max_events: int = 300) -> int:
    backend = _backend()
    with backend.db() as conn:
        rows = conn.execute(
            "SELECT * FROM news_events ORDER BY first_seen, last_updated LIMIT ?", (max_events,)
        ).fetchall()
        events = [dict(row) for row in rows]
        titles = _event_title_map(conn)
        parent = {event["id"]: event["id"] for event in events}

        def find(value: str) -> str:
            while parent[value] != value:
                parent[value] = parent[parent[value]]
                value = parent[value]
            return value

        def union(left: str, right: str) -> None:
            left_root, right_root = find(left), find(right)
            if left_root != right_root:
                parent[right_root] = left_root

        for index, left in enumerate(events):
            for right in events[index + 1:]:
                if _hours_apart(left.get("last_updated"), right.get("first_seen")) > 72:
                    continue
                left_titles = titles.get(left["id"]) or [left["canonical_title"]]
                right_titles = titles.get(right["id"]) or [right["canonical_title"]]
                if any(story_score(a, b) > 0 for a in left_titles for b in right_titles):
                    union(left["id"], right["id"])

        groups: dict[str, list[dict[str, Any]]] = {}
        for event in events:
            groups.setdefault(find(event["id"]), []).append(event)

        merged = 0
        for group in groups.values():
            if len(group) < 2:
                continue
            target = min(group, key=lambda event: event.get("first_seen") or "")
            for event in group:
                if event["id"] == target["id"]:
                    continue
                conn.execute("UPDATE news_items SET event_id=? WHERE event_id=?", (target["id"], event["id"]))
                conn.execute("DELETE FROM news_events WHERE id=?", (event["id"],))
                merged += 1
            _refresh_event(conn, target["id"])
        return merged


def rebuild_events() -> dict[str, int]:
    backend = _backend()
    with backend.db() as conn:
        conn.execute("UPDATE news_items SET event_id=NULL")
        conn.execute("DELETE FROM news_events")
    created = cluster_unassigned()
    merged = merge_similar_events()
    with backend.db() as conn:
        event_count = conn.execute("SELECT COUNT(*) AS n FROM news_events").fetchone()["n"]
    return {"created": created, "merged": merged, "events": event_count}


def ingest_all(
    fetcher=None,
    sources: Optional[list[dict[str, Any]]] = None,
    due_only: bool = False,
) -> dict[str, Any]:
    if not ingest_enabled():
        raise NewsroomError("news ingestion disabled")
    ensure_schema()
    backend = _backend()
    if sources is not None:
        approved = {row["id"]: row for row in source_rows(active_only=True)}
        try:
            requested = [row["id"] for row in sources]
            if len(requested) != len(set(requested)) or any(ident not in approved for ident in requested):
                raise ValueError
            source_list = [approved[ident] for ident in requested]
        except (ValueError, TypeError, KeyError):
            raise NewsroomError("requested feed was not explicitly configured and active") from None
    else:
        source_list = due_source_rows() if due_only else source_rows(active_only=True)
    if due_only and not source_list:
        return {"sources": 0, "fetched": 0, "inserted": 0, "pruned_items": 0, "new_events": 0, "merged_events": 0, "errors": [], "message": "No sources due."}
    started = _now()
    fetched = inserted = errors = 0
    error_rows = []
    for source in source_list:
        try:
            items = fetcher(source) if fetcher else fetch_source(source)
            fetched += len(items)
            inserted += ingest_source_items(source, items)
            with backend.db() as conn:
                conn.execute("UPDATE news_sources SET last_checked_at=?,last_error=NULL WHERE id=?", (_now(), source["id"]))
        except Exception as exc:
            errors += 1
            message = type(exc).__name__
            error_rows.append({"source": source["id"], "error": message})
            with backend.db() as conn:
                conn.execute("UPDATE news_sources SET last_checked_at=?,last_error=? WHERE id=?", (_now(), message, source["id"]))
    pruned_items = prune_low_value_items()
    created_events = cluster_unassigned()
    merged_events = merge_similar_events()
    with backend.db() as conn:
        conn.execute(
            "INSERT INTO news_ingest_runs(started_at,finished_at,source_count,fetched_count,inserted_count,error_count,errors_json) VALUES (?,?,?,?,?,?,?)",
            (started, _now(), len(source_list), fetched, inserted, errors, _json(error_rows)),
        )
    return {
        "sources": len(source_list),
        "fetched": fetched,
        "inserted": inserted,
        "pruned_items": pruned_items,
        "new_events": created_events,
        "merged_events": merged_events,
        "errors": error_rows,
    }


def check_sources(limit: int = 3) -> list[dict[str, Any]]:
    if not ingest_enabled():
        raise NewsroomError("news ingestion disabled")
    ensure_schema()
    results = []
    for source in source_rows(active_only=True):
        row = {"id": source["id"], "name": source["name"], "ok": False, "count": 0, "samples": []}
        try:
            items = fetch_source(source, limit=limit)
            row["ok"] = True
            row["count"] = len(items)
            row["samples"] = [item["title"][:160] for item in items[:2]]
        except Exception as exc:
            row["error"] = type(exc).__name__
        results.append(row)
    return results


def _event_row(conn, event_id: str) -> Optional[dict[str, Any]]:
    row = conn.execute("SELECT * FROM news_events WHERE id=?", (event_id,)).fetchone()
    if not row:
        return None
    event = dict(row)
    event["topics"] = _safe_list(event.pop("topics_json", "[]"))
    event["actors"] = _safe_list(event.pop("actors_json", "[]"))
    event["locations"] = _safe_list(event.pop("locations_json", "[]"))
    event["risk_flags"] = _safe_list(event.pop("risk_flags_json", "[]"))
    items = conn.execute(
        """SELECT i.title,i.summary,i.url,i.domain,i.published_at,i.fetched_at,i.scope,i.topics_json,s.name AS source_name,s.tier
           FROM news_items i JOIN news_sources s ON s.id=i.source_id WHERE i.event_id=? ORDER BY COALESCE(i.published_at,i.fetched_at) DESC""",
        (event_id,),
    ).fetchall()
    event["sources"] = [
        {
            "name": item["source_name"], "tier": item["tier"], "title": item["title"], "url": item["url"],
            "domain": item["domain"], "published_at": item["published_at"],
        }
        for item in [dict(value) for value in items]
    ]
    event["source_item_count"] = len({item["url"] for item in event["sources"]})
    return event


def _attach_decisions(conn, events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not events:
        return events
    event_ids = [event["id"] for event in events if event and event.get("id")]
    if not event_ids:
        return events
    placeholders = ",".join("?" for _ in event_ids)
    rows = conn.execute(
        f"SELECT event_id,decision,notes,decided_at,queue_status,queued_event_id FROM news_decisions WHERE event_id IN ({placeholders})",
        event_ids,
    ).fetchall()
    decisions = {row["event_id"]: dict(row) for row in rows}
    for event in events:
        value = decisions.get(event.get("id"), {})
        event["decision"] = value.get("decision") or "pending"
        event["owner_notes"] = value.get("notes") or ""
        event["decided_at"] = value.get("decided_at")
        event["queue_status"] = value.get("queue_status") or "not_queued"
        event["queued_event_id"] = value.get("queued_event_id")
    return events


def get_event(event_id: str) -> Optional[dict[str, Any]]:
    ensure_schema()
    backend = _backend()
    with backend.db() as conn:
        event = _event_row(conn, event_id)
        if not event:
            return None
        return _attach_decisions(conn, [event])[0]


def set_event_decision(
    event_id: str,
    decision: str,
    notes: str = "",
    queue_status: str = "not_queued",
    queued_event_id: Optional[str] = None,
) -> Optional[dict[str, Any]]:
    if decision not in {"approved", "rejected"}:
        raise ValueError("decision must be approved or rejected")
    ensure_schema()
    backend = _backend()
    with backend.db() as conn:
        exists = conn.execute("SELECT 1 FROM news_events WHERE id=?", (event_id,)).fetchone()
        if not exists:
            return None
        conn.execute(
            """INSERT OR REPLACE INTO news_decisions(event_id,decision,notes,decided_at,queue_status,queued_event_id)
               VALUES (?,?,?,?,?,?)""",
            (event_id, decision, str(notes or "").strip()[:4000], _now(), queue_status, queued_event_id),
        )
        return _attach_decisions(conn, [_event_row(conn, event_id)])[0]


def list_events(limit: int = 40, include_local: bool = False, topic: Optional[str] = None, scope: Optional[str] = None) -> list[dict[str, Any]]:
    ensure_schema()
    backend = _backend()
    where = ["1=1"]
    values: list[Any] = []
    if not include_local:
        where.append("scope != 'local'")
    if scope:
        where.append("scope = ?")
        values.append(scope)
    if topic:
        where.append("topics_json LIKE ?")
        values.append(f'%"{topic}"%')
    query = "SELECT id FROM news_events WHERE " + " AND ".join(where) + " ORDER BY last_updated DESC LIMIT ?"
    values.append(max(1, min(int(limit), 200)))
    with backend.db() as conn:
        rows = conn.execute(query, values).fetchall()
        events = [_event_row(conn, row["id"]) for row in rows]
        events = _attach_decisions(conn, [event for event in events if event])
    return [event for event in events if event]


def summary() -> dict[str, Any]:
    ensure_schema()
    backend = _backend()
    with backend.db() as conn:
        source_count = conn.execute("SELECT COUNT(*) AS n FROM news_sources WHERE active=1").fetchone()["n"]
        disabled_source_count = conn.execute("SELECT COUNT(*) AS n FROM news_sources WHERE active=0").fetchone()["n"]
        item_count = conn.execute("SELECT COUNT(*) AS n FROM news_items").fetchone()["n"]
        event_count = conn.execute("SELECT COUNT(*) AS n FROM news_events").fetchone()["n"]
        local_count = conn.execute("SELECT COUNT(*) AS n FROM news_events WHERE scope='local'").fetchone()["n"]
        held = conn.execute(
            "SELECT COUNT(*) AS n FROM news_events WHERE status IN ('developing','primary_only')"
        ).fetchone()["n"]
        decision_rows = conn.execute(
            "SELECT decision, COUNT(*) AS n FROM news_decisions GROUP BY decision"
        ).fetchall()
        decision_counts = {row["decision"]: row["n"] for row in decision_rows}
        queued_count = conn.execute(
            "SELECT COUNT(*) AS n FROM news_decisions WHERE queue_status IN ('queued','pending')"
        ).fetchone()["n"]
        run = conn.execute("SELECT * FROM news_ingest_runs ORDER BY id DESC LIMIT 1").fetchone()
        source_rows_data = [dict(row) for row in conn.execute(
            "SELECT id,name,active,last_checked_at,last_error,licence_note FROM news_sources ORDER BY active DESC,name"
        ).fetchall()]
    return {
        "sources": source_count,
        "disabled_sources": disabled_source_count,
        "items": item_count,
        "events": event_count,
        "local_excluded": local_count,
        "developing": held,
        "approved": decision_counts.get("approved", 0),
        "rejected": decision_counts.get("rejected", 0),
        "queued": queued_count,
        "last_run": dict(run) if run else None,
        "source_status": source_rows_data,
        "auto_ingest_enabled": os.environ.get("NEWSROOM_AUTO_INGEST", "0") == "1",
        "drafting_enabled": False,
        "publishing_enabled": False,
    }


def dashboard_payload(limit: int = 40, include_local: bool = False) -> dict[str, Any]:
    return {"summary": summary(), "events": list_events(limit=limit, include_local=include_local)}


class NewsroomScheduler(threading.Thread):
    def __init__(self, interval: int = DEFAULT_INTERVAL):
        super().__init__(name="newsroom-ingest", daemon=True)
        self.interval = max(60, int(interval))

    def run(self) -> None:
        while True:
            try:
                ingest_all(due_only=True)
            except Exception as exc:
                _backend().log("newsroom ingest error: " + type(exc).__name__)
            time.sleep(self.interval)


def start_scheduler(interval: int = DEFAULT_INTERVAL) -> NewsroomScheduler:
    scheduler = NewsroomScheduler(interval)
    scheduler.start()
    return scheduler


def main() -> None:
    import argparse
    parser = argparse.ArgumentParser(description="Read-only ASG newsroom")
    parser.add_argument("--ingest", action="store_true")
    parser.add_argument("--rebuild", action="store_true")
    parser.add_argument("--check-sources", action="store_true")
    parser.add_argument("--data-dir", default=None)
    args = parser.parse_args()
    backend = _backend()
    if args.data_dir:
        backend.DATA_DIR = Path(args.data_dir)
        backend.DB_PATH = backend.DATA_DIR / "ai_town.db"
        backend.LOG_DIR = backend.DATA_DIR / "logs"
    backend.init_db()
    if args.rebuild:
        print(json.dumps(rebuild_events(), ensure_ascii=False, indent=2))
    elif args.check_sources:
        print(json.dumps(check_sources(), ensure_ascii=False, indent=2))
    elif args.ingest:
        print(json.dumps(ingest_all(), ensure_ascii=False, indent=2))
    else:
        print(json.dumps(dashboard_payload(), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
