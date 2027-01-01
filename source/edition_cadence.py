"""Select one ASG edition from newsroom records without claiming it."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import datetime, timezone
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import news_auto_queue as queue


CHANNEL_ZONE = ZoneInfo("America/Los_Angeles")
DAILY_HOUR = 8
OCCUPIED = queue.OWNER_BLOCKED_STATUSES | {"approved_queued", "ready", "processing", "consumed", "cancelled"}


def _timestamp(value, at: datetime) -> datetime | None:
    try:
        stamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if stamp.utcoffset() is None or stamp > at:
            return None
        return stamp.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


def _corroborated_at(reports: dict) -> datetime | None:
    """Time by which two distinct publishers confirm the story, one independent."""
    independent = sorted(
        (stamp for (domain, tier), stamp in reports.items() if tier == "independent"),
        reverse=True,
    )
    pairs = [independent[1]] if len(independent) >= 2 else []
    for (domain, tier), stamp in reports.items():
        if tier == "primary":
            pairs.extend(min(stamp, other_stamp) for (other, role), other_stamp in reports.items()
                         if role == "independent" and other != domain)
    return max(pairs, default=None)


def _evidence(event: dict, at: datetime):
    # A feed refresh can advance last_updated even if none of the reporting is new.
    first_seen = _timestamp(event.get("first_seen"), at)
    original, daily = {}, {}
    publishers, independent, primary = set(), set(), set()
    for source in event.get("sources") or []:
        if not isinstance(source, dict):
            continue
        try:
            link = urlsplit(str(source.get("url") or ""))
            if link.scheme not in {"http", "https"} or not link.hostname:
                continue
        except ValueError:
            continue
        domain = (source.get("domain") or link.hostname).lower().removeprefix("www.")
        tier = source.get("tier")
        raw = source.get("published_at")
        published = _timestamp(raw, at)
        if raw and published is None:
            continue
        publishers.add(domain)
        if tier not in {"independent", "primary"}:
            continue
        (independent if tier == "independent" else primary).add(domain)
        key = (domain, tier)
        if published:
            original[key] = max(original.get(key, published), published)
        stamp = published or first_seen
        if stamp:
            daily[key] = max(daily.get(key, stamp), stamp)
    counts = {
        "source_count": min(event.get("source_count", 0), len(publishers)),
        "independent_source_count": min(event.get("independent_source_count", 0), len(independent)),
        "primary_source_count": min(event.get("primary_source_count", 0), len(primary)),
    }
    return counts, _corroborated_at(original), _corroborated_at(daily)


def _owner_blocked(event: dict) -> bool:
    return (
        str(event.get("decision") or "").lower() in {"held", "rejected"}
        or str(event.get("owner_notes") or "").lstrip().upper().startswith("HOLD:")
        or str(event.get("queue_status") or "").lower() in OCCUPIED
    )


def select_edition(events: Iterable[dict], state: dict, blocked: set, publications, at: datetime,
                   *, focus_event_id=None) -> dict | None:
    """Return the next eligible edition, or None when nothing is due.

    Pass completed public receipts as either an event-id mapping (the legacy
    covered-state format) or rows with event_id, title, video_id and published_at.
    The caller verifies public uploads before recording them and serializes claims.
    """
    if at.utcoffset() is None:
        raise ValueError("at must be timezone-aware")
    at = at.astimezone(timezone.utc)
    local = at.astimezone(CHANNEL_ZONE)
    daily_due = local.hour >= DAILY_HOUR
    blocked_ids = set(blocked) | set(state.get("event_ids", [])) | set(state.get("held_ids", []))
    known_titles = set(state.get("known_titles", [])) | set(state.get("titles", []))
    published_sources = set()
    rows = publications.items() if isinstance(publications, Mapping) else (
        (row.get("event_id"), row) for row in publications
    )
    for event_id, row in rows:
        if not row.get("video_id") or row.get("status", "published") not in {"published", "consumed", "public"}:
            continue
        if row.get("privacy_status", row.get("privacyStatus", "public")) != "public":
            continue
        blocked_ids.add(event_id)
        if row.get("title"):
            known_titles.add(row["title"])
        if row.get("story_title"):
            known_titles.add(row["story_title"])
        published_sources.update(row.get("source_urls") or [])
        published = _timestamp(row.get("published_at"), at)
        if published and published.astimezone(CHANNEL_ZONE).date() == local.date():
            daily_due = False

    events = list(events)
    for event in events:
        if _owner_blocked(event):
            blocked_ids.add(event.get("id"))
        if event.get("id") in blocked_ids and event.get("canonical_title"):
            known_titles.add(event["canonical_title"])
    history = {"event_ids": blocked_ids, "titles": state.get("titles", []), "known_titles": known_titles}
    best = best_key = None
    for event in events:
        event_id, title = event.get("id"), event.get("canonical_title")
        if focus_event_id is not None and event_id != focus_event_id:
            continue
        if not event_id or not title or event_id in blocked_ids or queue.duplicate_title(title, known_titles):
            continue
        if any(isinstance(source, dict) and source.get("url") in published_sources for source in event.get("sources") or []):
            continue
        counts, original, daily = _evidence(event, at)
        if not daily or counts["independent_source_count"] < 1:
            continue
        if counts["independent_source_count"] < 2 and counts["primary_source_count"] < 1:
            continue
        candidate = {**event, **counts, "last_updated": daily.isoformat()}
        # Breaking must be independently corroborated by dated source reporting.
        classification = queue.classify_story({**candidate, "last_updated": original.isoformat() if original else None}, at=at)
        breaking = classification["priority"] == "breaking"
        if not (breaking or daily_due):
            continue
        strict, _, score = queue.qualify(candidate, history, at=at)
        if not strict:
            if not daily_due or not queue.DISCOVERY_ENABLED:
                continue
            fallback = queue.discover_candidate([candidate], history, blocked_ids, at=at)
            if not fallback:
                continue
            _, score, _ = fallback
        stamp = original if breaking else daily
        key = (breaking, strict, score, stamp, event_id)
        if best_key is None or key > best_key:
            best_key = key
            best = {
                "event_id": event_id, "title": title, "reason": "daily" if daily_due else "breaking",
                "source": "automatic" if strict else "discovery", "reported_at": stamp.isoformat(),
                "classification": classification, "score": score,
            }
    return best
