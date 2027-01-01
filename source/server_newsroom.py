"""Poll ASG feeds and write the current edition candidate."""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile

import edition_cadence
import news_auto_queue as queue
import newsroom
import server_publish


class NewsDatabase:
    def __init__(self, path: Path):
        self.path = path

    @staticmethod
    def utcnow() -> str:
        return datetime.now(timezone.utc).isoformat()

    @contextmanager
    def db(self):
        with closing(sqlite3.connect(self.path, timeout=30)) as conn, conn:
            conn.row_factory = sqlite3.Row
            yield conn


def read_state(path: Path, default):
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default
    if not isinstance(value, type(default)):
        raise ValueError(f"Invalid state format in {path.name}")
    return value


def write_candidate(path: Path, candidate: dict) -> None:
    stream = NamedTemporaryFile(mode="w", dir=path.parent, encoding="utf-8", delete=False)
    temporary = Path(stream.name)
    try:
        with stream:
            json.dump(candidate, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def current_candidate(at: datetime, *, excluded=(), focus_event_id=None) -> tuple[str, dict | None]:
    if queue.PUBLISH_HOLD.exists():
        return "held", None
    if queue.LOCK.exists() or read_state(queue.QUEUE, {}).get("status") == "processing":
        return "locked", None
    if not queue.AUTO_SELECT_ENABLED:
        return "selection_disabled", None

    # Require readable history before allowing any new selection.
    covered = read_state(queue.COVERED, {})
    owner = read_state(queue.OWNER_QUEUE, {"items": []})
    if not isinstance(owner.get("items"), list):
        raise ValueError("Invalid owner queue")
    state = queue.covered_state()
    blocked = queue.owner_blocked_event_ids() | set(excluded)
    prior = covered.get("publications", {})
    publications = [dict(row, event_id=event_id) for event_id, row in prior.items()]
    publications.extend(read_state(queue.DATA / "server_publications.json", []))
    publications.extend(server_publish.cached_channel_history(queue.DATA / "server_channel_history.json", at) or [])
    events = newsroom.list_events(limit=200)
    selection = edition_cadence.select_edition(events, state, blocked, publications, at, focus_event_id=focus_event_id)
    if selection is None:
        return "empty", None
    event = next(event for event in events if event["id"] == selection["event_id"])
    with NewsDatabase(queue.DATA / "server_newsroom.sqlite3").db() as conn:
        summaries = dict(conn.execute("SELECT url,summary FROM news_items WHERE event_id=?", (event["id"],)))
    for source in event["sources"]:
        source["summary"] = summaries.get(source["url"]) or ""
    return "candidate", {**selection, "event": event, "selected_at": at.isoformat()}


def poll() -> dict:
    if not newsroom.ingest_enabled():
        return {"status": "ingest_disabled"}
    queue.DATA.mkdir(parents=True, exist_ok=True)
    candidate_path = queue.DATA / "server_candidate.json"
    newsroom.set_backend(NewsDatabase(queue.DATA / "server_newsroom.sqlite3"))
    result = {}
    try:
        ingest = newsroom.ingest_all(due_only=True)
        result = {key: ingest[key] for key in ("sources", "fetched", "inserted", "new_events", "merged_events")}
        result["failed_sources"] = [entry["source"] for entry in ingest["errors"]]
        if result["sources"] and len(result["failed_sources"]) == result["sources"]:
            status, candidate = "all_feeds_failed", None
        else:
            status, candidate = current_candidate(datetime.now(timezone.utc))
        if candidate is None:
            candidate_path.unlink(missing_ok=True)
        else:
            write_candidate(candidate_path, candidate)
            result["event_id"] = candidate["event_id"]
            result["reason"] = candidate["reason"]
        return {**result, "status": status}
    except Exception as exc:
        candidate_path.unlink(missing_ok=True)
        # Feed and filesystem exceptions can contain URLs or private paths.
        return {**result, "status": "error", "error_type": type(exc).__name__}


if __name__ == "__main__":
    summary = poll()
    print(json.dumps(summary), flush=True)
    raise SystemExit(int(summary["status"] in {"error", "all_feeds_failed"}))
