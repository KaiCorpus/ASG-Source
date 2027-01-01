"""Run one locked ASG production and publication cycle."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import edition_cadence
import news_auto_queue as queue
import newsroom
import server_newsroom as desk
import server_publish as publisher


HERE = Path(__file__).resolve().parent
ACCOUNT = set()


def now():
    return datetime.now(timezone.utc)


def job_key(event_id):
    return hashlib.sha256(event_id.encode()).hexdigest()


def local_day(stamp):
    return stamp.astimezone(edition_cadence.CHANNEL_ZONE).date()


def as_time(value):
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.utcoffset() is None:
        raise ValueError("timezone missing")
    return parsed


def matching_edition(pinned, live, at, edition=None):
    """A materially changed source packet, owner's instruction, or news day requires a new review."""
    if not pinned or not live or local_day(as_time(pinned["selected_at"])) != local_day(at):
        return False
    if any(pinned.get(k) != live.get(k) for k in ("event_id", "title", "reason")):
        return False
    max_age = 6 if pinned["reason"] == "breaking" else 24 if pinned.get("source") == "discovery" else 48
    age = (at - as_time(pinned["reported_at"])).total_seconds()
    if not 0 <= age <= 3600 * max_age:
        return False
    first, latest = pinned["event"], live["event"]
    if any(first.get(k) != latest.get(k) for k in ("owner_notes", "decision")):
        return False
    if any(set(first.get(k) or []) != set(latest.get(k) or []) for k in ("risk_flags", "topics")):
        return False
    def versions(event):
        # Feeds can add another syndicated URL or bump the timestamp without changing the underlying text.
        result = {}
        for row in event.get("sources", []):
            if row.get("url"):
                version = tuple(" ".join(str(row.get(k) or "").split()).casefold() for k in ("tier", "title", "summary"))
                result.setdefault(row["url"], set()).add(version)
        return result
    old, new = versions(first), versions(latest)
    used = {row["url"] for row in (edition or {}).get("sources", []) if row.get("url")} or set(old)
    if any(url not in old or new.get(url) != old[url] for url in used):
        return False
    old_text = {version for items in old.values() for version in items}
    corrections = re.compile(r"\b(correction|corrects|corrected|retract(?:s|ed|ion)|rescinded|misreported|walks back|denies|disputes)\b", re.I)
    return not any(version not in old_text and corrections.search(" ".join(version[1:]))
                   for items in new.values() for version in items)


def verified(receipt):
    return publisher.valid_published_receipt(receipt)


def merge_receipts(data, ledger):
    index = data / "server_publications.json"
    rows = desk.read_state(index, [])
    if any(not verified(row) for row in rows) or len({row["event_id"] for row in rows}) != len(rows):
        raise ValueError("invalid publication index")
    known = {row["event_id"]: row["video_id"] for row in rows}
    changed = False
    for path in sorted(ledger.glob("*/receipt.json")):
        receipt = publisher.read_json(path)
        if not verified(receipt) or path.parent.name != job_key(receipt["event_id"]):
            raise ValueError("invalid publication receipt")
        event, video = receipt["event_id"], receipt["video_id"]
        if event in known:
            if known[event] != video:
                raise ValueError("conflicting verified receipts")
            continue
        job = data / "server_jobs" / path.parent.name
        packet = desk.read_state(job / "candidate.json", {})
        edition = desk.read_state(job / "edition.json", {})
        if packet.get("event_id") == event:
            receipt["story_title"] = packet.get("title")
        if edition.get("event_id") == event:
            receipt["source_urls"] = [row["url"] for row in edition.get("sources", []) if row.get("url")]
        rows.append(receipt)
        known[event] = video
        changed = True
    if changed:
        publisher.atomic_json(index, rows)


def recover_public_intents(ledger, state):
    """Only observe uncertain public transitions. A stale upload is never made public here."""
    publisher.require_youtube_enabled()
    client = None
    for path in sorted(ledger.glob("*/upload.json")):
        if (path.parent / "receipt.json").exists():
            continue
        entry = publisher.read_json(path)
        if not entry.get("public_intent") or not entry.get("video_id"):
            continue
        event_id = entry["event_id"]
        if entry["channel_id"] != publisher.CHANNEL_ID or path.parent.name != job_key(event_id):
            raise ValueError("invalid upload journal")
        settled = state.get("retired_private", {}).get(event_id)
        if (isinstance(settled, dict) and settled.get("revision") == path.stat().st_mtime_ns
                and settled.get("check_after", 0) > now().timestamp()):
            continue
        if client is None:
            client = publisher.YouTube(publisher.token_file())
            client.channel()
        video = client.video(entry["video_id"])
        if video.get("status", {}).get("privacyStatus") != "public":
            if now().timestamp() - path.stat().st_mtime < 600:
                raise publisher.PublishIssue("public_transition_pending", "deferred")
            # Recheck settled private videos periodically, or immediately if the upload journal changes.
            state.setdefault("retired_private", {})[event_id] = {
                "revision": path.stat().st_mtime_ns, "check_after": now().timestamp() + 3600,
            }
            continue
        publisher.ready(video)
        receipt = {"status": "published", "privacy_status": "public", "channel_id": publisher.CHANNEL_ID,
                   "event_id": event_id, "title": entry["metadata"]["snippet"]["title"],
                   "video_id": video["id"], "url": "https://www.youtube.com/watch?v=" + video["id"],
                   "published_at": video["snippet"]["publishedAt"], "verified_at": now().isoformat()}
        if not verified(receipt):
            raise ValueError("invalid observed publication")
        publisher.atomic_json(path.parent / "receipt.json", receipt)


def prepared(job, event_id):
    qc = desk.read_state(job / "qc.json", {})
    if qc.get("event_id") != event_id or qc.get("status") != "PASS" or not (job / "edition.json").is_file():
        return False
    try:
        if not publisher.presentation_passed(publisher.read_json(job / "edition.json"), qc):
            return False
        with (job / "final.mp4").open("rb") as stream:
            return publisher.file_hash(stream) == qc.get("sha256")
    except FileNotFoundError:
        return False


def produce(job):
    try:
        result = subprocess.run([sys.executable, str(HERE / "server_produce.py"), str(job)],
                                cwd=HERE, capture_output=True, text=True, encoding="utf-8", timeout=3600)
    except (OSError, subprocess.TimeoutExpired):
        return {"status": "held", "reason": "producer_unavailable", "retryable": True}
    try:
        report = json.loads(result.stdout.strip().splitlines()[-1])
        if not isinstance(report, dict):
            raise ValueError
    except (ValueError, IndexError):
        return {"status": "held", "reason": "producer_unavailable", "retryable": True}
    if result.returncode == 0 and report.get("status") == "PASS":
        return {"status": "PASS"}
    # Keep raw subprocess output, including external article text and account diagnostics, out of the journal.
    reason = str(report.get("reason", ""))
    safe = re.fullmatch(r"[A-Za-z][A-Za-z0-9 ()_.,-]{0,120}", reason)
    return {"status": "held", "reason": reason if safe else "production_held",
            "retryable": report.get("retryable") is True}


def global_pause(state, issue, phase):
    previous = state.get("pause", {})
    attempts = previous.get("attempts", 0) + 1 if previous.get("reason") == issue["reason"] else 1
    delay = min(3600, 300 * 2 ** min(attempts - 1, 4))
    if issue["reason"] in ACCOUNT or issue["reason"] in publisher.QUOTA_ERRORS:
        delay = 3600
    state["pause"] = {**issue, "phase": phase, "attempts": attempts, "until": now().timestamp() + delay,
                      "token_revision": publisher.token_revision(publisher.token_file())}
    return {**issue, "phase": phase, "retry_in_seconds": delay}


def sideline(state, event_id, reason, *, terminal=False):
    jobs = state.setdefault("jobs", {})
    attempts = jobs.get(event_id, {}).get("attempts", 0) + 1
    delay = 48 * 3600 if terminal or attempts >= 3 else 900 * 4 ** (attempts - 1)
    jobs[event_id] = {"reason": reason, "attempts": attempts, "until": now().timestamp() + delay}
    state.pop("active_event", None)
    return {"status": "held", "event_id": event_id, "reason": reason, "retry_in_seconds": delay}


def excluded(state, at):
    return {event for event, info in state.get("jobs", {}).items() if info["until"] > at.timestamp()}


def cycle(data, state, save, prepare_only):
    if not prepare_only:
        try:
            publisher.require_youtube_enabled()
        except publisher.PublishIssue as issue:
            return issue.result()
    jobs, ledger = data / "server_jobs", data / "server_uploads"
    merge_receipts(data, ledger)
    pause = state.get("pause", {})
    if (pause.get("until", 0) > now().timestamp()
            and (pause.get("phase") == "production" or not prepare_only)
            and pause.get("token_revision") == publisher.token_revision(publisher.token_file())):
        return {k: pause[k] for k in ("status", "reason", "phase")}
    if not prepare_only:
        try:
            recover_public_intents(ledger, state)
        except publisher.PublishIssue as issue:
            return global_pause(state, issue.result(), "publishing")
        merge_receipts(data, ledger)
    database = data / "server_newsroom.sqlite3"
    if not database.is_file():
        return {"status": "deferred", "reason": "newsroom_database_missing"}
    newsroom.set_backend(desk.NewsDatabase(database))

    def current(focus_event_id=None, at=None):
        at = at or now()
        return desk.current_candidate(at, excluded=excluded(state, at), focus_event_id=focus_event_id)

    def next_candidate(at=None):
        active = state.get("active_event")
        status, live = current(active, at)
        return current(at=at) if active and not live and status == "empty" else (status, live)

    checked_at = None
    def refresh_history():
        nonlocal checked_at
        at = now()
        path = data / "server_channel_history.json"
        if checked_at and publisher.cached_channel_history(path, at) is not None:
            return at
        check = publisher.preflight(history_path=path, at=at)
        if check.get("channel_id") != publisher.CHANNEL_ID:
            raise publisher.PublishIssue(check.get("reason", "wrong_youtube_channel"), check.get("status", "held"))
        if publisher.cached_channel_history(path, at) is None:
            raise publisher.PublishIssue("incomplete_channel_history", "deferred")
        checked_at = at
        return at

    last_issue = None
    # Rotate past story-specific holds on this tick. Persistent cooldowns protect the next tick.
    for _ in range(3):
        status, live = next_candidate()
        if live and not prepare_only:
            try:
                at = refresh_history()
            except publisher.PublishIssue as issue:
                return global_pause(state, issue.result(), "publishing")
            status, live = next_candidate(at)
            if state.get("pause", {}).get("phase") == "publishing":
                state.pop("pause", None)
        if not live:
            state.pop("active_event", None)
            if status == "empty":
                return last_issue or {"status": "empty", "reason": "no_eligible_daily_or_breaking_story",
                                      "cooling_down": len(excluded(state, now()))}
            return {"status": status}
        event_id = live["event_id"]
        job = jobs / job_key(event_id)
        journal = ledger / job.name / "upload.json"
        pinned = desk.read_state(job / "candidate.json", {})
        edition = desk.read_state(job / "edition.json", {})
        fresh = matching_edition(pinned, live, now(), edition)
        if journal.exists() and not fresh:
            last_issue = sideline(state, event_id, "changed_edition_with_existing_upload", terminal=True)
            save()
            continue
        job.mkdir(parents=True, exist_ok=True, mode=0o700)
        state["active_event"] = event_id
        save()
        needs_render = not fresh or not prepared(job, event_id)
        if needs_render:
            if journal.exists():
                last_issue = sideline(state, event_id, "existing_upload_requires_original_render", terminal=True)
                save()
                continue
            # Clear the old QC *before* replacing its pinned packet, including across a crash.
            (job / "qc.json").unlink(missing_ok=True)
            publisher.atomic_json(job / "candidate.json", live)
            report = produce(job)
            if report["status"] != "PASS":
                if report["retryable"]:
                    return global_pause(state, {"status": "deferred", "reason": report["reason"]}, "production")
                last_issue = sideline(state, event_id, report["reason"])
                save()
                continue
            if not prepared(job, event_id):
                last_issue = sideline(state, event_id, "production_qc_missing")
                save()
                continue
            if state.get("pause", {}).get("phase") == "production":
                state.pop("pause", None)
            pinned = live
            edition = desk.read_state(job / "edition.json", {})

        def eligible():
            merge_receipts(data, ledger)
            at = now() if prepare_only else refresh_history()
            _, selected = current(event_id, at)
            return matching_edition(pinned, selected, at, edition)

        try:
            still_eligible = eligible()
        except publisher.PublishIssue as issue:
            return global_pause(state, issue.result(), "publishing")
        if not still_eligible:
            last_issue = sideline(state, event_id, "candidate_changed_during_production")
            save()
            continue
        if prepare_only:
            return {"status": "prepared", "event_id": event_id, "job": str(job)}
        result = publisher.publish_job(job, ledger_dir=ledger, before_public=eligible)
        if result["status"] == "published":
            if not verified(result):
                raise ValueError("invalid publisher result")
            merge_receipts(data, ledger)
            state.pop("active_event", None)
            state.pop("pause", None)
            state.get("jobs", {}).pop(event_id, None)
            return result
        reason = result["reason"]
        if reason in ACCOUNT or reason in publisher.QUOTA_ERRORS or reason in {
            "network_error", "http_429", "incomplete_channel_history", "missing_channel_uploads_playlist",
        }:
            return global_pause(state, result, "publishing")
        if result["status"] == "deferred":
            # Poll the same upload next tick; only private bytes can exist before public intent.
            attempts = state.get("upload_polls", {}).get(event_id, 0) + 1
            state.setdefault("upload_polls", {})[event_id] = attempts
            if attempts < 12:
                return {**result, "event_id": event_id}
        last_issue = sideline(state, event_id, reason, terminal=journal.exists())
        save()
    return last_issue or {"status": "empty"}


def tick(prepare_only=False):
    if not prepare_only:
        try:
            publisher.require_youtube_enabled()
        except publisher.PublishIssue as issue:
            return issue.result()
    data = queue.DATA
    if not data.is_dir():
        return {"status": "deferred", "reason": "newsroom_data_missing"}
    try:
        with publisher.event_lock(data / "server_worker.lock"):
            path = data / "server_worker_state.json"
            state = desk.read_state(path, {})
            def save():
                publisher.atomic_json(path, state)
            result = cycle(data, state, save, prepare_only)
            save()
            return result
    except publisher.PublishIssue as issue:
        return issue.result()
    except Exception as exc:
        return {"status": "error", "reason": type(exc).__name__}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prepare-only", action="store_true")
    result = tick(parser.parse_args().prepare_only)
    print(json.dumps(result, ensure_ascii=False), flush=True)
    raise SystemExit(int(result["status"] == "error"))
