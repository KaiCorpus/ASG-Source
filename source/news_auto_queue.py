"""Maintain a zero-model, event-driven queue for ASG shorts."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import time
import tempfile
import urllib.parse
import urllib.request
import urllib.error
from datetime import datetime, timezone
from pathlib import Path


ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data-newsroom"
QUEUE = DATA / "auto_short_queue.json"
COVERED = DATA / "auto_short_covered.json"
OWNER_QUEUE = DATA / "owner_short_queue.json"
LOCK = DATA / "auto_short_processing.lock"
PUBLISH_HOLD = DATA / "auto_short_publish_hold.json"
DB = DATA / "ai_town.db"
API = "http://127.0.0.1:8766/api/news/events?limit=200"

DEFAULT_COVERED_IDS = []
DEFAULT_COVERED_TITLES = []

BRAND_TOPICS = {"politics", "war", "history", "economy", "humanitarian"}
MAJOR_TOPICS = {"politics", "war", "history", "economy"}
AUTO_MIN_SOURCE_COUNT = 3
AUTO_MIN_CONFIDENCE = 0.60
AUTO_SOFT_RISK_MIN_SOURCES = 4
AUTO_SOFT_RISK_MIN_CONFIDENCE = 0.75
MAJOR_MIN_SOURCE_COUNT = 3
MAJOR_MIN_CONFIDENCE = 0.80
PROCESSING_STALE_MINUTES = 120
AUTO_SELECT_ENABLED = os.environ.get("NEWS_AUTO_SELECT", "0") == "1"
DISCOVERY_ENABLED = os.environ.get("NEWS_AUTO_DISCOVER", "0") == "1"
OWNER_BLOCKED_STATUSES = {"held", "rejected", "queued", "published"}

DISCOVERY_MAX_AGE_HOURS = 24
DISCOVERY_MIN_CONFIDENCE = 0.50
DISCOVERY_MIN_SOURCE_COUNT = 2
DISCOVERY_WORD_RE = re.compile(r"[a-z][a-z'\-]{2,}")
DISCOVERY_BRAND_WORDS = frozenset({
    # politics and governance
    "election", "elections", "vote", "votes", "voter", "voters", "ballot", "ballots",
    "president", "presidential", "prime", "minister", "chancellor", "parliament",
    "parliamentary", "congress", "senate", "senator", "governor", "government",
    "coalition", "opposition", "cabinet", "diplomat", "diplomacy", "summit", "treaty",
    "sanctions", "referendum", "inauguration", "impeachment", "legislation", "court",
    "courts", "judge", "judges", "ruling", "verdict", "prosecutor", "indictment",
    "lawsuit", "justice", "police", "protest", "protests", "unrest", "riot", "coup",
    "martial", "asylum", "immigration", "migrant", "migrants", "border",
    # war and security
    "war", "warfare", "ceasefire", "truce", "strike", "strikes", "airstrike", "drone",
    "drones", "missile", "missiles", "military", "troops", "soldiers", "army", "navy",
    "invasion", "offensive", "occupation", "nato", "security", "intelligence",
    "terrorism", "militant", "militants", "insurgent", "rebels",
    # economy
    "economy", "economic", "economics", "inflation", "recession", "tariff", "tariffs",
    "trade", "market", "markets", "stocks", "shares", "oil", "gas", "energy", "prices",
    "bank", "banks", "banking", "currency", "debt", "deficit", "budget", "unemployment",
    "wages", "housing", "mortgage", "growth", "gdp", "investment", "investor",
    "investors", "shipping", "port", "ports",
    # humanitarian and disaster
    "refugee", "refugees", "humanitarian", "aid", "famine", "drought", "earthquake",
    "flood", "floods", "wildfire", "wildfires", "hurricane", "typhoon", "cyclone",
    "disaster", "outbreak", "epidemic", "pandemic", "killed", "deaths", "injured",
    "crash", "explosion", "displaced", "displacement", "shelter", "crisis",
    # history
    "history", "historical", "archive", "archives", "anniversary", "reparations",
    "slavery", "colonial", "colonialism", "independence", "revolution", "legacy",
    "museum", "heritage",
})

HARD_BLOCKED_RISKS = {
    "graphic_media",
    "minors",
    "private_individuals",
    "legal_allegation",
    "attribution_conflict",
}
SOFT_RISKS = {"casualty_claim", "operational_detail"}

LOCALIZATION_SCHEMA_VERSION = 1
LOCALIZATION_LANGUAGES = {
    "es": {"name": "Spanish (Latin America)", "audio": "local_qwen3_tts"},
    "fr": {"name": "French", "audio": "local_qwen3_tts"},
    "hi": {"name": "Hindi", "audio": "youtube_auto_dubbing"},
    "ar": {"name": "Arabic (Modern Standard)", "audio": "youtube_auto_dubbing"},
}


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def localization_spec() -> dict:
    return {
        "required": True,
        "source_language": "en",
        "languages": {
            code: dict(config) for code, config in LOCALIZATION_LANGUAGES.items()
        },
        "same_video_id": True,
        "duplicate_uploads_allowed": False,
        "required_live_checks": {
            "title_description": "PASS",
            "captions": "PASS",
            "audio": "PASS",
        },
        "receipt_schema_version": LOCALIZATION_SCHEMA_VERSION,
    }


def validate_localization_receipt(video_id: str, receipt: dict) -> dict:
    if not isinstance(receipt, dict):
        raise RuntimeError("Localization receipt must be a JSON object.")
    if receipt.get("schema_version") != LOCALIZATION_SCHEMA_VERSION:
        raise RuntimeError("Localization receipt has an unsupported schema_version.")
    if receipt.get("video_id") != video_id:
        raise RuntimeError("Localization receipt video_id does not match --video-id.")
    if receipt.get("status") != "PASS":
        raise RuntimeError("Localization receipt status must be PASS.")
    if receipt.get("source_language") != "en":
        raise RuntimeError("Localization receipt source_language must be en.")
    languages = receipt.get("languages")
    if not isinstance(languages, dict):
        raise RuntimeError("Localization receipt is missing the languages object.")
    normalized = {}
    for code, config in LOCALIZATION_LANGUAGES.items():
        row = languages.get(code)
        if not isinstance(row, dict):
            raise RuntimeError(f"Localization receipt is missing language {code}.")
        for field in ("title_description", "captions", "audio"):
            if row.get(field) != "PASS":
                raise RuntimeError(f"Localization {code} {field} is not PASS.")
        if row.get("name") and row.get("name") != config["name"]:
            raise RuntimeError(f"Localization {code} name does not match the required language.")
        normalized[code] = {
            "name": config["name"],
            "audio_policy": config["audio"],
            "title_description": "PASS",
            "captions": "PASS",
            "audio": "PASS",
        }
    return {
        "status": "PASS",
        "source_language": "en",
        "languages": normalized,
    }


def load(path: Path, default):
    if not path.exists():
        return default
    try:
        if path.is_symlink():
            raise ValueError
        value = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(value, dict):
            raise ValueError
        return value
    except (OSError, ValueError):
        raise ValueError("Invalid legacy queue state; holding selection") from None


def save(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    stream = tempfile.NamedTemporaryFile(mode="w", dir=path.parent, encoding="utf-8", delete=False)
    temporary = Path(stream.name)
    try:
        with stream:
            json.dump(value, stream, indent=2, ensure_ascii=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def sync_decision_status() -> None:
    if not DB.exists():
        return
    current = load(QUEUE, {})
    event_id = current.get("event_id")
    source_status = current.get("status")
    status = {
        "ready": "queued",
        "processing": "processing",
        "consumed": "consumed",
        "cancelled": "cancelled",
        "held": "held",
    }.get(source_status)
    if not event_id or not status:
        return
    with sqlite3.connect(DB) as conn:
        conn.execute("UPDATE news_decisions SET queue_status=? WHERE event_id=?", (status, event_id))


def fetch_events() -> list[dict]:
    if not AUTO_SELECT_ENABLED or os.environ.get("NEWS_AUTO_SELECT", "0") != "1":
        raise ValueError("legacy automatic selection disabled")
    if API != "http://127.0.0.1:8766/api/news/events?limit=200":
        raise ValueError("legacy endpoint is not the expected local API")

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            raise ValueError("legacy local API redirects are forbidden")

    # Only the explicitly enabled, fixed loopback endpoint; no environment proxies.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    try:
        request = urllib.request.Request(API, headers={"User-Agent": "ASG-Reader/1.0"})
        with opener.open(request, timeout=10) as response:
            if response.status != 200:
                raise ValueError("legacy local API returned an unexpected status")
            body = response.read(2 * 1024 * 1024 + 1)
    except urllib.error.HTTPError:
        raise ValueError("legacy local API request failed") from None
    except OSError:
        # Only a connection failure may fall back to the historical local database.
        try:
            import town_backend as backend
            import newsroom as local_newsroom
            backend.DATA_DIR = DATA
            backend.DB_PATH = DATA / "ai_town.db"
            backend.LOG_DIR = DATA / "logs"
            local_newsroom.set_backend(backend)
            return local_newsroom.list_events(limit=200)
        except Exception:
            raise ValueError("legacy local API and database unavailable") from None
    if len(body) > 2 * 1024 * 1024:
        raise ValueError("legacy local API response exceeds size limit")
    try:
        payload = json.loads(body.decode("utf-8"))
        rows = payload["data"]
        if not isinstance(rows, list) or len(rows) > 200 or not all(isinstance(row, dict) for row in rows):
            raise ValueError
        return rows
    except (UnicodeError, KeyError, TypeError, ValueError):
        raise ValueError("invalid legacy local API response; holding selection") from None


DUPLICATE_STOPWORDS = frozenset({
    "the","and","for","with","from","into","over","after","before","while","that","this",
    "its","his","her","their","our","your","was","were","has","have","had","are","will",
    "would","could","should","not","but","says","said","new","one","two","three","more",
    "than","amid","about","again","still","now","just","only","how","why","what","who",
    "when","where","which","against","between","under","during","ahead","back","out","off",
})


GENERIC_TITLE_WORDS = frozenset({
    "president","presidential","minister","prime","government","leader","leaders","official",
    "officials","party","parties","coalition","election","elections","vote","votes","voters",
    "talks","crisis","deal","protest","protests","police","forces","military","chief",
    "policy","plan","plans","state","country","nation","public","report",
})


def _owner_titles(mtime_ns: int) -> tuple:
    """Titles of every queued, held, rejected or published owner item, cached by mtime."""
    items = load(OWNER_QUEUE, {"items": []}).get("items", [])
    titles = []
    for item in items:
        event = item.get("event") or {}
        title = str(event.get("canonical_title") or item.get("title") or "").strip()
        if title:
            titles.append(title)
    return tuple(dict.fromkeys(titles))


def content_tokens(title: str) -> list:
    words = re.findall(r"[a-z0-9']+", str(title).lower().replace("\u2019", "\u0027"))
    tokens = []
    for word in words:
        word = word.replace("\u0027s", "").strip("\u0027")
        if len(word) < 3 or word in DUPLICATE_STOPWORDS:
            continue
        tokens.append(word)
    return tokens


def significant_bigrams(title: str) -> set:
    tokens = content_tokens(title)
    pairs = set()
    for a, b in zip(tokens, tokens[1:]):
        if a in GENERIC_TITLE_WORDS or b in GENERIC_TITLE_WORDS:
            continue
        if len(a) >= 5 and len(b) >= 5 and max(len(a), len(b)) >= 8:
            pairs.add((a, b))
    return pairs


def capitalised_entities(title: str) -> set:
    found = re.findall(r"\b[A-Z][a-zA-Z]{2,}", str(title))
    return {word.lower().replace("\u0027s", "").strip("\u0027") for word in found} - DUPLICATE_STOPWORDS


def duplicate_title(candidate: str, known) -> str | None:
    """Catch a reworded headline about a story that is already held, rejected or covered.

    Exact-substring markers miss paraphrase, and held events used to contribute an id without
    a title, so a second run could re-claim a held story under a new headline. This compares
    the shared institution phrase ("constitutional court") within the same named entity.
    """
    if not candidate:
        return None
    entities = capitalised_entities(candidate)
    bigrams = significant_bigrams(candidate)
    for other in known:
        if not other:
            continue
        if str(other).strip().casefold() == str(candidate).strip().casefold():
            return other
        if not entities & capitalised_entities(other):
            continue
        if bigrams & significant_bigrams(other):
            return other
    return None


def covered_state() -> dict:
    state = load(COVERED, {})
    state.setdefault("event_ids", [])
    state.setdefault("titles", [])
    state.setdefault("held_ids", [])
    for event_id in DEFAULT_COVERED_IDS:
        if event_id not in state["event_ids"]:
            state["event_ids"].append(event_id)
    for title in DEFAULT_COVERED_TITLES:
        if title not in state["titles"]:
            state["titles"].append(title)
    owner_mtime = OWNER_QUEUE.stat().st_mtime_ns if OWNER_QUEUE.exists() else 0
    state["known_titles"] = list(dict.fromkeys(state["titles"] + list(_owner_titles(owner_mtime))))
    return state


def owner_blocked_event_ids() -> set[str]:
    owner = load(OWNER_QUEUE, {"items": []})
    blocked = set()
    for item in owner.get("items", []):
        event_id = item.get("event_id")
        if not event_id:
            continue
        notes = str(item.get("owner_notes") or "")
        if item.get("status") in OWNER_BLOCKED_STATUSES or notes.lstrip().upper().startswith("HOLD:"):
            blocked.add(event_id)
    return blocked


def age_hours(value: str | None, *, at: datetime | None = None) -> float:
    if not value:
        return 999.0
    try:
        event_time = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if event_time.tzinfo is None:
            event_time = event_time.replace(tzinfo=timezone.utc)
        return max(0.0, ((at or datetime.now(timezone.utc)) - event_time).total_seconds() / 3600)
    except Exception:
        return 999.0


def qualify(event: dict, state: dict, *, at: datetime | None = None) -> tuple[bool, str, float]:
    if event.get("id") in state["event_ids"]:
        return False, "already covered", 0.0
    if event.get("id") in state.get("held_ids", []):
        return False, "previously held event", 0.0
    if str(event.get("decision") or "").strip().lower() == "rejected":
        return False, "owner-rejected event", 0.0
    if str(event.get("owner_notes") or "").lstrip().upper().startswith("HOLD:"):
        return False, "owner-held event", 0.0
    if any(marker.lower() in event.get("canonical_title", "").lower() for marker in state["titles"]):
        return False, "title already covered", 0.0
    reworded = duplicate_title(event.get("canonical_title", ""), state.get("known_titles") or state["titles"])
    if reworded:
        return False, f"reworded duplicate of: {reworded[:70]}", 0.0
    if event.get("status") not in {"corroborated", "developing"}:
        return False, "status below editorial threshold", 0.0
    if int(event.get("source_count", 0)) < AUTO_MIN_SOURCE_COUNT:
        return False, f"fewer than {AUTO_MIN_SOURCE_COUNT} sources", 0.0
    if float(event.get("confidence", 0.0)) < AUTO_MIN_CONFIDENCE:
        return False, f"confidence below {AUTO_MIN_CONFIDENCE:.2f}", 0.0
    age = age_hours(event.get("last_updated"), at=at)
    if age > 48:
        return False, "older than 48 hours", 0.0
    risks = set(event.get("risk_flags") or [])
    blocked = sorted(HARD_BLOCKED_RISKS.intersection(risks))
    if blocked:
        return False, "blocked risk flags: " + ", ".join(blocked), 0.0
    soft = sorted(SOFT_RISKS.intersection(risks))
    if soft and (
        int(event.get("source_count", 0)) < AUTO_SOFT_RISK_MIN_SOURCES
        or float(event.get("confidence", 0.0)) < AUTO_SOFT_RISK_MIN_CONFIDENCE
    ):
        return (
            False,
            f"sensitive risk flags require {AUTO_SOFT_RISK_MIN_SOURCES} sources and confidence {AUTO_SOFT_RISK_MIN_CONFIDENCE:.2f}: "
            + ", ".join(soft),
            0.0,
        )
    if not set(event.get("topics") or []).intersection(BRAND_TOPICS):
        return False, "outside brand topics", 0.0
    if int(event.get("independent_source_count", 0)) < 2 and int(event.get("primary_source_count", 0)) < 1:
        return False, "source independence below threshold", 0.0
    recency = max(0.0, 48 - age)
    topic_bonus = 8 if any(topic in {"politics", "war", "economy", "humanitarian"} for topic in event.get("topics") or []) else 0
    score = (
        float(event.get("confidence", 0.0)) * 100
        + int(event.get("independent_source_count", 0)) * 18
        + int(event.get("source_count", 0)) * 8
        + min(20.0, recency * 0.5)
        + topic_bonus
    )
    return True, "qualified", round(score, 2)


def discovery_brand_match(event: dict) -> bool:
    """Return True when the event is plausibly inside the ASG editorial scope."""
    if set(event.get("topics") or []).intersection(BRAND_TOPICS):
        return True
    parts = [str(event.get("canonical_title") or "")]
    for source in event.get("sources") or []:
        if isinstance(source, dict):
            parts.append(str(source.get("title") or ""))
    words = set(DISCOVERY_WORD_RE.findall(" ".join(parts).lower()))
    return bool(words.intersection(DISCOVERY_BRAND_WORDS))


def discover_candidate(
    events: list[dict],
    state: dict,
    blocked: set[str] | None = None,
    *,
    at: datetime | None = None,
) -> tuple[dict, float, str] | None:
    """Pick the best recent brand story when strict qualification finds nothing.

    Discovery is a lower-volume fallback, not an owner override: explicit
    rejections and holds stay blocked, hard safety flags stay blocked, and
    sensitive stories still need four sources and 0.75 confidence.
    """
    blocked_ids = blocked or set()
    best = None
    best_key = None
    for event in events:
        event_id = event.get("id")
        if not event_id or event_id in state["event_ids"] or event_id in state.get("held_ids", []):
            continue
        if event_id in blocked_ids:
            continue
        if str(event.get("decision") or "").strip().lower() == "rejected":
            continue
        if str(event.get("owner_notes") or "").lstrip().upper().startswith("HOLD:"):
            continue
        title = str(event.get("canonical_title") or "")
        if any(marker and marker.lower() in title.lower() for marker in state["titles"]):
            continue
        if event.get("status") not in {"corroborated", "developing"}:
            continue
        age = age_hours(event.get("last_updated"), at=at)
        if age > DISCOVERY_MAX_AGE_HOURS:
            continue
        source_count = int(event.get("source_count", 0))
        confidence = float(event.get("confidence", 0.0))
        if source_count < DISCOVERY_MIN_SOURCE_COUNT:
            continue
        if int(event.get("independent_source_count", 0)) < 2 and int(event.get("primary_source_count", 0)) < 1:
            continue
        if confidence < DISCOVERY_MIN_CONFIDENCE:
            continue
        risks = set(event.get("risk_flags") or [])
        if risks.intersection(HARD_BLOCKED_RISKS):
            continue
        if risks.intersection(SOFT_RISKS) and (
            source_count < AUTO_SOFT_RISK_MIN_SOURCES or confidence < AUTO_SOFT_RISK_MIN_CONFIDENCE
        ):
            continue
        if not discovery_brand_match(event):
            continue
        recency = max(0.0, DISCOVERY_MAX_AGE_HOURS - age)
        score = (
            confidence * 100
            + int(event.get("independent_source_count", 0)) * 18
            + source_count * 8
            + min(20.0, recency)
            + (10.0 if event.get("status") == "corroborated" else 0.0)
        )
        key = (round(score, 2), str(event.get("last_updated") or ""))
        if best_key is None or key > best_key:
            reason = (
                f"autonomous discovery: {source_count} sources "
                f"({int(event.get('independent_source_count', 0))} independent), "
                f"confidence {confidence:.2f}, {age:.1f}h old"
            )
            best_key = key
            best = (event, round(score, 2), reason)
    return best


def classify_story(event: dict, *, at: datetime | None = None) -> dict:
    """Assign the editorial tier and visual treatment without invoking a model."""
    confidence = float(event.get("confidence", 0.0))
    source_count = int(event.get("source_count", 0))
    independent = int(event.get("independent_source_count", 0))
    primary = int(event.get("primary_source_count", 0))
    topics = set(event.get("topics") or [])
    risks = set(event.get("risk_flags") or [])
    reasons = []

    if confidence < MAJOR_MIN_CONFIDENCE:
        reasons.append(f"confidence below {MAJOR_MIN_CONFIDENCE:.2f}")
    if source_count < MAJOR_MIN_SOURCE_COUNT:
        reasons.append(f"fewer than {MAJOR_MIN_SOURCE_COUNT} sources")
    if independent < 2 and primary < 1:
        reasons.append("source independence below major-story threshold")
    if not topics.intersection(MAJOR_TOPICS):
        reasons.append("outside major-story topics")
    if risks.intersection(SOFT_RISKS):
        reasons.append("sensitive risk flags force a non-graphic photo treatment")
    if risks.intersection(HARD_BLOCKED_RISKS):
        reasons.append("hard safety risk blocks automatic major treatment")

    major = not reasons
    age = age_hours(event.get("last_updated"), at=at)
    format_profile = "history_series" if "history" in topics else "news_brief"
    visual_mode = "photos_only"
    target_duration = [75, 95] if format_profile == "history_series" else [60, 80]
    return {
        "story_tier": "major" if major else "standard",
        "visual_mode": visual_mode,
        "format_profile": format_profile,
        "target_duration_seconds": target_duration,
        "priority": "breaking" if major and age <= 6 else "standard",
        "major_reasons": reasons,
        "confidence": confidence,
        "source_count": source_count,
        "independent_source_count": independent,
        "primary_source_count": primary,
        "topics": sorted(topics),
        "risk_flags": sorted(risks),
    }


def _processing_lock() -> dict | None:
    lock = load(LOCK, None)
    if not isinstance(lock, dict) or not lock.get("event_id"):
        return None
    try:
        started = datetime.fromisoformat(str(lock.get("started_at")).replace("Z", "+00:00"))
        age_minutes = (datetime.now(timezone.utc) - started).total_seconds() / 60
    except Exception:
        age_minutes = PROCESSING_STALE_MINUTES + 1
    if age_minutes > PROCESSING_STALE_MINUTES:
        LOCK.unlink(missing_ok=True)
        current = load(QUEUE, {})
        if current.get("status") == "processing" and current.get("event_id") == lock.get("event_id"):
            current["status"] = "ready"
            current["recovered_at"] = now()
            current["message"] = "Recovered stale processing lock."
            save(QUEUE, current)
            sync_decision_status()
        return None
    return lock


def claim_ready_event() -> dict:
    lock = _processing_lock()
    current = load(QUEUE, {})
    if lock:
        return {
            "status": "locked",
            "claimed": False,
            "event_id": lock.get("event_id"),
            "started_at": lock.get("started_at"),
            "message": "Another production run owns the queue.",
        }
    if current.get("status") != "ready" or not current.get("event_id"):
        return {
            "status": current.get("status") or "empty",
            "claimed": False,
            "event_id": current.get("event_id"),
            "message": current.get("message") or "No ready event to claim.",
        }
    event_id = current["event_id"]
    if event_id in covered_state()["event_ids"]:
        current["status"] = "empty"
        current["message"] = "Ready event is already covered."
        save(QUEUE, current)
        return {"status": "empty", "claimed": False, "event_id": event_id, "message": current["message"]}

    current["status"] = "processing"
    current["claimed_at"] = now()
    save(QUEUE, current)
    save(LOCK, {
        "event_id": event_id,
        "started_at": now(),
        "pid": os.getpid(),
        "title": (current.get("event") or {}).get("canonical_title"),
        "visual_mode": current.get("visual_mode", "photos_only"),
        "story_tier": current.get("story_tier", "standard"),
        "format_profile": current.get("format_profile", "news_brief"),
    })
    sync_decision_status()
    return {
        "status": "processing",
        "claimed": True,
        "event_id": event_id,
        "title": (current.get("event") or {}).get("canonical_title"),
        "packet": current.get("packet_dir"),
        "packet_file": str(Path(current["packet_dir"]) / "event.json") if current.get("packet_dir") else None,
        "story_tier": current.get("story_tier", "standard"),
        "visual_mode": current.get("visual_mode", "photos_only"),
        "format_profile": current.get("format_profile", "news_brief"),
        "target_duration_seconds": current.get("target_duration_seconds", [60, 80]),
        "priority": current.get("priority", "standard"),
        "owner_notes": current.get("owner_notes", ""),
        "localization": current.get("localization", localization_spec()),
        "localization_required": list(LOCALIZATION_LANGUAGES),
        "started_at": current["claimed_at"],
    }


def complete_processing(
    video_id: str,
    video_url: str | None = None,
    localization_receipt_path: str | Path | None = None,
) -> dict:
    current = load(QUEUE, {})
    lock = load(LOCK, {})
    event_id = current.get("event_id") or lock.get("event_id")
    if current.get("status") != "processing" or not event_id:
        raise RuntimeError("No processing event to complete.")
    if lock.get("event_id") and lock.get("event_id") != event_id:
        raise RuntimeError("Processing lock does not match the queued event.")
    if not localization_receipt_path:
        raise RuntimeError("--complete requires --localization-receipt with four-language PASS evidence.")
    receipt_path = Path(localization_receipt_path).expanduser().resolve()
    receipt = load(receipt_path, None)
    if receipt is None:
        raise RuntimeError(f"Localization receipt is missing or unreadable: {receipt_path}")
    localization = validate_localization_receipt(video_id, receipt)
    title = (current.get("event") or {}).get("canonical_title")
    url = video_url or f"https://www.youtube.com/shorts/{video_id}"
    completed_at = now()

    current["status"] = "consumed"
    current["completed_at"] = completed_at
    current["video_id"] = video_id
    current["video_url"] = url
    current["localization"] = localization
    current["localization_receipt"] = str(receipt_path)
    current["message"] = "Published after agent QC passed."
    save(QUEUE, current)

    owner = load(OWNER_QUEUE, {"items": []})
    for item in owner.get("items", []):
        if item.get("event_id") == event_id:
            item["status"] = "published"
            item["published_at"] = completed_at
            item["video_id"] = video_id
            item["video_url"] = url
    save(OWNER_QUEUE, owner)

    state = covered_state()
    state.setdefault("publications", {})
    if event_id not in state["event_ids"]:
        state["event_ids"].append(event_id)
    if title and title not in state["titles"]:
        state["titles"].append(title)
    state["publications"][event_id] = {
        "video_id": video_id,
        "url": url,
        "published_at": completed_at,
        "localization": localization,
        "localization_receipt": str(receipt_path),
    }
    save(COVERED, state)
    LOCK.unlink(missing_ok=True)
    PUBLISH_HOLD.unlink(missing_ok=True)
    sync_decision_status()
    return {
        "status": "consumed",
        "event_id": event_id,
        "title": title,
        "video_id": video_id,
        "video_url": url,
        "localization_status": localization["status"],
    }


def record_external_publication(
    event_id: str,
    video_id: str,
    video_url: str | None = None,
    note: str = "",
    localization_status: str = "NOT_VERIFIED",
    publication_source: str = "external_owner",
    clear_matching_hold: bool = True,
) -> dict:
    """Reconcile a published video without pretending the normal gate passed."""
    owner = load(OWNER_QUEUE, {"items": []})
    owner_item = next((item for item in owner.get("items", []) if item.get("event_id") == event_id), None)
    current = load(QUEUE, {})
    queue_event = current.get("event") if current.get("event_id") == event_id else None
    event = (owner_item or {}).get("event") or queue_event or {}
    title = event.get("canonical_title") or (owner_item or {}).get("title")
    if not title:
        raise RuntimeError("Cannot reconcile publication without the originating event title.")
    url = video_url or f"https://www.youtube.com/shorts/{video_id}"
    published_at = now()
    publication = {
        "video_id": video_id,
        "url": url,
        "published_at": published_at,
        "publication_source": str(publication_source or "external_owner")[:200],
        "note": str(note or "")[:2000],
        "localization_status": str(localization_status or "NOT_VERIFIED")[:200],
    }

    if owner_item is not None:
        owner_item["status"] = "published"
        owner_item["published_at"] = published_at
        owner_item["video_id"] = video_id
        owner_item["video_url"] = url
        owner_item["publication_source"] = publication["publication_source"]
        owner_item["localization_status"] = publication["localization_status"]
        if note:
            owner_item["publication_note"] = publication["note"]
    save(OWNER_QUEUE, owner)

    state = covered_state()
    if event_id not in state["event_ids"]:
        state["event_ids"].append(event_id)
    if title not in state["titles"]:
        state["titles"].append(title)
    state.setdefault("publications", {})
    state["publications"][event_id] = publication
    save(COVERED, state)

    hold_cleared = False
    hold = load(PUBLISH_HOLD, None)
    if clear_matching_hold and isinstance(hold, dict) and hold.get("event_id") == event_id:
        hold_cleared = True
        PUBLISH_HOLD.unlink(missing_ok=True)

    if current.get("event_id") == event_id and current.get("status") in {"ready", "processing", "held"}:
        current["status"] = "consumed"
        current["completed_at"] = published_at
        current["video_id"] = video_id
        current["video_url"] = url
        if publication["publication_source"] == "auto_english_only":
            current["message"] = "Published by automation with localization deferred until the flagship release."
        else:
            current["message"] = "Owner published externally; publication reconciled."
        current["publication_source"] = publication["publication_source"]
        current["localization_status"] = publication["localization_status"]
        save(QUEUE, current)

    lock = load(LOCK, {})
    if lock.get("event_id") == event_id:
        LOCK.unlink(missing_ok=True)

    sync_decision_status()
    return {
        "status": "reconciled",
        "event_id": event_id,
        "title": title,
        "video_id": video_id,
        "video_url": url,
        "publication_source": publication["publication_source"],
        "localization_status": publication["localization_status"],
        "hold_cleared": hold_cleared,
    }


def hold_processing(reason: str) -> dict:
    current = load(QUEUE, {})
    lock = load(LOCK, {})
    lock_event_id = lock.get("event_id")
    if current.get("status") == "processing" and current.get("event_id"):
        event_id = current["event_id"]
        current["status"] = "held"
        current["held_at"] = now()
        current["message"] = str(reason or "Production held by QC.")[:4000]
        save(QUEUE, current)
        held_at = current["held_at"]
        message = current["message"]
    elif lock_event_id:
        # A watcher can promote the next event while an old lock remains. Close
        # only the locked event and leave the newer queue item untouched.
        event_id = lock_event_id
        held_at = now()
        message = str(reason or "Production held by QC.")[:4000]
    else:
        raise RuntimeError("No processing event to hold.")
    owner = load(OWNER_QUEUE, {"items": []})
    for item in owner.get("items", []):
        if item.get("event_id") == event_id:
            item["status"] = "held"
            item["held_at"] = held_at
            item["hold_reason"] = message
    save(OWNER_QUEUE, owner)
    state = covered_state()
    if event_id not in state["held_ids"]:
        state["held_ids"].append(event_id)
        save(COVERED, state)
    LOCK.unlink(missing_ok=True)
    sync_decision_status()
    return {"status": "held", "event_id": event_id, "reason": message}


def build_packet(event: dict, score: float | None, source: str, owner_notes: str = "") -> dict:
    packet_dir = ROOT.parent / "outputs" / "asg-auto-queue" / event["id"]
    classification = classify_story(event)
    format_profile = classification["format_profile"]
    target_duration = classification["target_duration_seconds"]
    is_history = format_profile == "history_series"
    requirements = [
        "Honor the owner_notes field; it contains the owner's requested angle, details, exclusions, or emphasis.",
        "Open immediately: the spoken hook and strongest visual must begin by 0.5 seconds; no logo animation, intro card, or stale review-master wording.",
        "Use at least two independent sources or one primary plus one independent source.",
        "Separate confirmed reporting from analysis and historical context.",
        "Use licensed stills, original maps/graphics and a credited source ledger.",
        "Do not use graphic violence, casualty spectacle, minors, or operational military detail.",
        "Localization gate: create reviewed Spanish, French, Hindi and Arabic title, description and manual-caption packages; apply them to this same video ID; verify every track live before publishing; never create duplicate localized uploads.",
        "Run agent QC and publish only if the checks pass.",
    ]
    if is_history:
        requirements += [
            "History profile: build a numbered documentary episode, one concrete question per part, 75-95 seconds total.",
            "Use a cold open on the incident or strongest archival image, then rehook with a new fact or visual turn every 10-12 seconds.",
            "Use archival photos, original maps, charts and motion graphics only. Do not build 3D environments or run Blender.",
            "End on the consequence and a new unresolved question or next-part tease, never a recap.",
        ]
    else:
        requirements += [
            "News profile: use a 60-80 second retention-first brief, hard cap 85 seconds.",
            "Open on the sharpest confirmed fact or contradiction; establish stakes by 5 seconds and rehook at roughly 15, 30, and 45 seconds.",
            "Do not open on charts, data panels, or duplicated branding; use one statistic per beat and one focal visual at a time.",
            "Use photos, maps, and motion graphics only. Do not build 3D environments or run Blender.",
            "End on the decision or unresolved consequence, never a summary recap.",
        ]
    packet = {
        "status": "ready",
        "classification_version": 3,
        "event_id": event["id"],
        "score": score,
        "story_tier": classification["story_tier"],
        "visual_mode": classification["visual_mode"],
        "format_profile": format_profile,
        "target_duration_seconds": target_duration,
        "priority": classification["priority"],
        "localization": localization_spec(),
        "localization_required": list(LOCALIZATION_LANGUAGES),
        "classification": classification,
        "queued_at": now(),
        "source": source,
        "owner_notes": owner_notes.strip(),
        "event": event,
        "editorial_brief": {
            "format": "ASG history series" if is_history else "ASG news brief",
            "format_profile": format_profile,
            "target_seconds": f"{target_duration[0]}-{target_duration[1]}",
            "hard_max_seconds": 95 if is_history else 85,
            "requirements": requirements,
        },
        "packet_dir": str(packet_dir),
    }
    packet_dir.mkdir(parents=True, exist_ok=True)
    save(packet_dir / "event.json", packet)
    return packet


def promote_owner_queue() -> dict | None:
    state = covered_state()
    current = load(QUEUE, {})
    if current.get("status") == "processing":
        if _processing_lock():
            return None
        current = load(QUEUE, {})
    if (
        current.get("status") == "ready"
        and current.get("event_id") not in state["event_ids"]
        and (AUTO_SELECT_ENABLED or current.get("source") == "owner")
    ):
        if int(current.get("classification_version", 0)) < 3 and current.get("event"):
            current = build_packet(
                current["event"],
                current.get("score"),
                source=current.get("source", "owner"),
                owner_notes=current.get("owner_notes", ""),
            )
            save(QUEUE, current)
        return {
            "status": "ready",
            "event_id": current.get("event_id"),
            "title": (current.get("event") or {}).get("canonical_title"),
            "message": "queue already has an unprocessed event",
        }
    owner = load(OWNER_QUEUE, {"items": []})
    items = owner.setdefault("items", [])
    for item in items:
        if item.get("status") not in {"pending", "requeued"}:
            continue
        event = item.get("event") or {}
        event_id = event.get("id") or item.get("event_id")
        if not event_id or event_id in state["event_ids"]:
            continue
        packet = build_packet(
            event,
            item.get("score"),
            source="owner",
            owner_notes=item.get("owner_notes", ""),
        )
        item["status"] = "queued"
        item["queued_at"] = now()
        save(OWNER_QUEUE, owner)
        save(QUEUE, packet)
        return {
            "status": "ready",
            "event_id": event_id,
            "title": event.get("canonical_title"),
            "packet": str(packet["packet_dir"]),
            "source": "owner",
        }
    save(OWNER_QUEUE, owner)
    return None


def queue_owner_event(event: dict, notes: str = "") -> dict:
    state = covered_state()
    event_id = event.get("id")
    if not event_id:
        raise ValueError("event id is required")
    if event_id in state["event_ids"]:
        raise ValueError("event is already covered")
    if event_id in state["held_ids"]:
        state["held_ids"].remove(event_id)
        save(COVERED, state)
    owner = load(OWNER_QUEUE, {"items": []})
    items = owner.setdefault("items", [])
    items[:] = [item for item in items if item.get("event_id") != event_id]
    item = {
        "event_id": event_id,
        "event": event,
        "score": None,
        "owner_notes": str(notes or "").strip()[:4000],
        "approved_at": now(),
        "status": "pending",
    }
    items.append(item)
    save(OWNER_QUEUE, owner)
    promoted = promote_owner_queue()
    if promoted:
        return promoted
    return {"status": "pending", "event_id": event_id, "message": "queued behind the current production item"}


def research_story(path: Path) -> dict:
    """Validate an agent-researched story and queue it for immediate production."""
    payload = load(path, None)
    if not isinstance(payload, dict):
        raise ValueError("research file must be a JSON object")
    title = str(payload.get("canonical_title") or "").strip()
    canonical_url = str(payload.get("canonical_url") or "").strip()
    if len(title) < 20:
        raise ValueError("canonical_title must be a specific headline of at least 20 characters")
    if not canonical_url.startswith(("http://", "https://")):
        raise ValueError("canonical_url must be an http(s) URL")
    topics = [str(topic).strip().lower() for topic in (payload.get("topics") or []) if str(topic).strip()]
    if not set(topics).intersection(BRAND_TOPICS):
        raise ValueError("topics must include at least one of: " + ", ".join(sorted(BRAND_TOPICS)))
    raw_sources = payload.get("sources")
    if not isinstance(raw_sources, list) or len(raw_sources) < 2:
        raise ValueError("at least two sources are required")
    sources = []
    domains = set()
    for raw in raw_sources:
        if not isinstance(raw, dict):
            raise ValueError("each source must be a JSON object")
        url = str(raw.get("url") or "").strip()
        source_title = str(raw.get("title") or "").strip()
        name = str(raw.get("name") or "").strip()
        tier = str(raw.get("tier") or "independent").strip().lower()
        if not url.startswith(("http://", "https://")):
            raise ValueError(f"source URL must be http(s): {url!r}")
        if not source_title or not name:
            raise ValueError("every source needs a name and title")
        if tier not in {"primary", "independent", "lead"}:
            raise ValueError(f"source tier must be primary, independent or lead: {tier!r}")
        domain = str(raw.get("domain") or urllib.parse.urlparse(url).netloc).strip().lower()
        domain = domain.removeprefix("www.")
        if not domain:
            raise ValueError(f"could not determine source domain: {url!r}")
        if domain in domains:
            raise ValueError("sources must come from distinct domains for independence")
        domains.add(domain)
        published_at = raw.get("published_at")
        if published_at:
            try:
                datetime.fromisoformat(str(published_at).replace("Z", "+00:00"))
            except ValueError as exc:
                raise ValueError(f"invalid published_at: {published_at!r}") from exc
            if age_hours(str(published_at)) > 48:
                raise ValueError(f"source is older than 48 hours: {published_at}")
        sources.append({
            "name": name,
            "tier": tier,
            "title": source_title,
            "url": url,
            "domain": domain,
            "published_at": published_at,
        })
    independent = sum(1 for source in sources if source["tier"] == "independent")
    primary = sum(1 for source in sources if source["tier"] == "primary")
    lead = sum(1 for source in sources if source["tier"] == "lead")
    if independent < 2 and not (primary >= 1 and independent >= 1):
        raise ValueError("need at least two independent sources or one primary plus one independent")
    confidence = payload.get("confidence")
    if confidence is None:
        confidence = min(0.9, 0.55 + 0.1 * min(4, independent + primary))
    confidence = float(confidence)
    if not 0.0 <= confidence <= 1.0:
        raise ValueError("confidence must be between 0 and 1")
    if confidence < 0.60:
        raise ValueError("confidence must be at least 0.60 for an autonomous research fallback")
    risk_flags = [str(flag).strip().lower() for flag in (payload.get("risk_flags") or []) if str(flag).strip()]
    blocked = sorted(HARD_BLOCKED_RISKS.intersection(risk_flags))
    if blocked:
        raise ValueError("blocked risk flags: " + ", ".join(blocked))
    soft = sorted(SOFT_RISKS.intersection(risk_flags))
    if soft and (len(sources) < AUTO_SOFT_RISK_MIN_SOURCES or confidence < AUTO_SOFT_RISK_MIN_CONFIDENCE):
        raise ValueError(
            f"sensitive risk flags require {AUTO_SOFT_RISK_MIN_SOURCES} sources and confidence "
            f"{AUTO_SOFT_RISK_MIN_CONFIDENCE:.2f}: " + ", ".join(soft)
        )
    state = covered_state()
    match = next((marker for marker in state["titles"] if marker and marker.lower() in title.lower()), None)
    if match:
        raise ValueError(f"story is already covered by title marker: {match}")
    reworded = duplicate_title(title, state["known_titles"])
    if reworded:
        raise ValueError(f"story is a reworded duplicate of an existing or held story: {reworded}")
    owner = load(OWNER_QUEUE, {"items": []})
    blocked_titles = set()
    blocked_urls = set()
    for item in owner.get("items", []):
        notes = str(item.get("owner_notes") or "")
        if item.get("status") not in OWNER_BLOCKED_STATUSES and not notes.lstrip().upper().startswith("HOLD:"):
            continue
        owner_event = item.get("event") or {}
        owner_title = str(owner_event.get("canonical_title") or "").strip().casefold()
        if owner_title:
            blocked_titles.add(owner_title)
        for key in ("canonical_url",):
            value = str(owner_event.get(key) or "").strip()
            if value:
                blocked_urls.add(value)
        for source in owner_event.get("sources") or []:
            value = str((source or {}).get("url") or "").strip()
            if value:
                blocked_urls.add(value)
    if title.casefold() in blocked_titles or canonical_url in blocked_urls or any(
        source["url"] in blocked_urls for source in sources
    ):
        raise ValueError("story is owner-held or owner-rejected")
    event_id = "event-" + hashlib.sha1((canonical_url or title).encode("utf-8")).hexdigest()[:20]
    if event_id in state["event_ids"]:
        raise ValueError("story is already covered by event id")
    timestamp = now()
    event = {
        "id": event_id,
        "canonical_title": title,
        "canonical_url": canonical_url,
        "first_seen": timestamp,
        "last_updated": timestamp,
        "scope": str(payload.get("scope") or "international").strip() or "international",
        "source_count": len(sources),
        "independent_source_count": independent,
        "primary_source_count": primary,
        "lead_source_count": lead,
        "confidence": confidence,
        "status": "corroborated" if independent >= 2 or (primary >= 1 and independent >= 1) else "developing",
        "created_at": timestamp,
        "updated_at": timestamp,
        "topics": topics,
        "actors": list(payload.get("actors") or []),
        "locations": list(payload.get("locations") or []),
        "risk_flags": risk_flags,
        "sources": sources,
        "source_item_count": len(sources),
        "decision": "pending",
        "owner_notes": "",
        "decided_at": None,
        "queue_status": "not_queued",
        "queued_event_id": None,
        "research_fallback": {
            "researched_at": timestamp,
            "rationale": str(payload.get("rationale") or "").strip()[:2000],
            "research_file": str(path),
        },
    }
    queued = queue_owner_event(event)
    claim = claim_ready_event()
    return {
        "status": claim.get("status"),
        "claimed": bool(claim.get("claimed")),
        "event_id": event_id,
        "title": title,
        "queue": queued,
        "claim": claim,
    }


def reject_owner_event(event_id: str) -> dict:
    owner = load(OWNER_QUEUE, {"items": []})
    items = owner.setdefault("items", [])
    for item in items:
        if item.get("event_id") == event_id:
            item["status"] = "rejected"
            item["rejected_at"] = now()
    save(OWNER_QUEUE, owner)
    current = load(QUEUE, {})
    if current.get("event_id") == event_id and current.get("status") == "ready":
        current["status"] = "cancelled"
        current["cancelled_at"] = now()
        current["message"] = "Owner disapproved this topic."
        save(QUEUE, current)
    promoted = promote_owner_queue()
    return {"status": "rejected", "next": promoted}


def run_once() -> dict:
    sync_decision_status()
    publish_hold = load(PUBLISH_HOLD, None)
    if isinstance(publish_hold, dict) and publish_hold.get("status") == "held":
        return {
            "status": "held",
            "event_id": publish_hold.get("event_id"),
            "title": publish_hold.get("title"),
            "message": publish_hold.get("message") or "Publication is globally held.",
            "checked_at": now(),
        }
    current = load(QUEUE, {})
    if current.get("status") == "processing":
        lock = _processing_lock()
        if lock:
            return {
                "status": "processing",
                "event_id": current.get("event_id"),
                "title": (current.get("event") or {}).get("canonical_title"),
                "message": "A production run already owns the queue.",
            }
    state = covered_state()
    owner_result = promote_owner_queue()
    if owner_result:
        return owner_result
    current = load(QUEUE, {})
    if not AUTO_SELECT_ENABLED:
        if current.get("status") == "ready" and current.get("source") != "owner":
            current["status"] = "empty"
            current["checked_at"] = now()
            current["message"] = "Waiting for owner approval before production."
            current.pop("event_id", None)
            current.pop("event", None)
            save(QUEUE, current)
            return {"status": "empty", "checked_at": current["checked_at"], "message": current["message"]}
        if current.get("status") == "ready" and current.get("source") == "owner":
            return {
                "status": "ready",
                "event_id": current.get("event_id"),
                "title": (current.get("event") or {}).get("canonical_title"),
                "message": "owner-approved production item ready",
            }
        return {
            "status": "empty",
            "checked_at": current.get("checked_at") or now(),
            "message": current.get("message") or "Waiting for owner approval before production.",
        }
    if current.get("status") == "ready" and current.get("event_id") not in state["event_ids"]:
        return {"status": "ready", "event_id": current.get("event_id"), "message": "queue already has an unprocessed event"}
    events = fetch_events()
    candidates = []
    rejected = []
    owner_blocked = owner_blocked_event_ids()
    for event in events:
        if event.get("id") in owner_blocked:
            rejected.append({"event_id": event.get("id"), "title": event.get("canonical_title"), "reason": "owner-held or owner-rejected event"})
            continue
        ok, reason, score = qualify(event, state)
        if ok:
            candidates.append((score, event, reason))
        else:
            rejected.append({"event_id": event.get("id"), "title": event.get("canonical_title"), "reason": reason})
    candidates.sort(key=lambda row: row[0], reverse=True)
    if not candidates and DISCOVERY_ENABLED:
        discovered = discover_candidate(events, state, owner_blocked)
        if discovered:
            event, score, reason = discovered
            packet = build_packet(event, score, source="auto_discovery")
            packet["discovery"] = {
                "selected_at": now(),
                "gate": "autonomous_discovery",
                "reason": reason,
                "max_age_hours": DISCOVERY_MAX_AGE_HOURS,
                "min_confidence": DISCOVERY_MIN_CONFIDENCE,
                "strict_candidates": 0,
            }
            save(Path(packet["packet_dir"]) / "event.json", packet)
            save(QUEUE, packet)
            save(COVERED, state)
            return {
                "status": "ready",
                "event_id": event["id"],
                "score": score,
                "title": event.get("canonical_title"),
                "source": "auto_discovery",
                "discovery": packet["discovery"],
                "rejected_sample": rejected[:10],
            }
    if not candidates:
        result = {
            "status": "empty",
            "checked_at": now(),
            "events_scanned": len(events),
            "message": "No event meets the automatic production threshold.",
            "rejected_sample": rejected[:10],
        }
        save(QUEUE, result)
        save(COVERED, state)
        return result
    score, event, _ = candidates[0]
    packet = build_packet(event, score, source="automatic")
    save(QUEUE, packet)
    save(COVERED, state)
    return {"status": "ready", "event_id": event["id"], "score": score, "title": event.get("canonical_title"), "packet": str(packet["packet_dir"])}


def run_cycle() -> dict:
    queued = run_once()
    if queued.get("status") != "ready":
        return queued
    claimed = claim_ready_event()
    return {**queued, "queue_result": queued, "claim": claimed}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--cycle", action="store_true")
    parser.add_argument("--claim", action="store_true")
    parser.add_argument("--complete", action="store_true")
    parser.add_argument("--hold", action="store_true")
    parser.add_argument("--record-published", action="store_true")
    parser.add_argument("--event-id")
    parser.add_argument("--video-id")
    parser.add_argument("--video-url")
    parser.add_argument("--localization-receipt")
    parser.add_argument("--localization-status")
    parser.add_argument("--publication-source", default="external_owner")
    parser.add_argument("--publication-note")
    parser.add_argument("--reason")
    parser.add_argument("--interval", type=int, default=900)
    parser.add_argument("--research-file", help="Queue a validated agent-researched story JSON and claim it")
    args = parser.parse_args()
    if args.research_file:
        print(json.dumps(research_story(Path(args.research_file).expanduser().resolve()), indent=2, ensure_ascii=False))
        return 0
    if args.cycle:
        print(json.dumps(run_cycle(), indent=2, ensure_ascii=False))
        return 0
    if args.claim:
        print(json.dumps(claim_ready_event(), indent=2, ensure_ascii=False))
        return 0
    if args.complete:
        if not args.video_id:
            parser.error("--complete requires --video-id")
        if not args.localization_receipt:
            parser.error("--complete requires --localization-receipt")
        print(json.dumps(complete_processing(args.video_id, args.video_url, args.localization_receipt), indent=2, ensure_ascii=False))
        return 0
    if args.hold:
        if not args.reason:
            parser.error("--hold requires --reason")
        print(json.dumps(hold_processing(args.reason), indent=2, ensure_ascii=False))
        return 0
    if args.record_published:
        if not args.event_id or not args.video_id:
            parser.error("--record-published requires --event-id and --video-id")
        print(json.dumps(record_external_publication(
            args.event_id,
            args.video_id,
            args.video_url,
            note=args.publication_note or "",
            localization_status=args.localization_status or "NOT_VERIFIED",
            publication_source=args.publication_source,
        ), indent=2, ensure_ascii=False))
        return 0
    if args.once:
        print(json.dumps(run_once(), indent=2, ensure_ascii=False))
        return 0
    while True:
        try:
            result = run_once()
            print(json.dumps(result, ensure_ascii=False), flush=True)
        except Exception as exc:
            print(json.dumps({"status": "error", "checked_at": now(), "error": type(exc).__name__}, ensure_ascii=False), flush=True)
        time.sleep(max(60, args.interval))


if __name__ == "__main__":
    raise SystemExit(main())
