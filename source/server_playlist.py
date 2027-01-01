"""Maintain playlist placement for this server's verified public editions."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import time
from urllib.parse import urlencode

import server_publish as pub


TITLE = "News & Analysis | ASG"
LEDGER = Path(__file__).resolve().parent / "data-newsroom" / "server_uploads"


def playlist_id(client):
    params = {"part": "snippet", "mine": "true", "maxResults": 50}
    matches = set()
    for _ in range(8):
        _, _, page = client.json("GET", pub.API + "/playlists?" + urlencode(params))
        if not isinstance(page.get("items"), list):
            raise pub.PublishIssue("incomplete_playlist_list", "deferred")
        for row in page["items"]:
            snippet = row.get("snippet", {})
            if snippet.get("channelId") == pub.CHANNEL_ID and snippet.get("title") == TITLE and row.get("id"):
                matches.add(row["id"])
        if not page.get("nextPageToken"):
            break
        params["pageToken"] = page["nextPageToken"]
    else:
        raise pub.PublishIssue("playlist_scan_incomplete", "deferred")
    if len(matches) != 1:
        raise pub.PublishIssue("named_playlist_missing_or_ambiguous", "deferred")
    return matches.pop()


def membership(client, playlist, video):
    params = {"part": "snippet", "playlistId": playlist, "videoId": video, "maxResults": 5}
    _, _, result = client.json("GET", pub.API + "/playlistItems?" + urlencode(params))
    rows = result.get("items")
    if not isinstance(rows, list):
        raise pub.PublishIssue("incomplete_membership_readback", "deferred")
    for row in rows:
        snippet = row.get("snippet", {})
        resource = snippet.get("resourceId", {})
        if (snippet.get("playlistId") == playlist and resource.get("kind") == "youtube#video"
                and resource.get("videoId") == video and row.get("id")):
            return row["id"]
    if rows or result.get("nextPageToken"):
        raise pub.PublishIssue("unexpected_membership_readback", "deferred")
    return None


def maintain_one(folder, receipt, state, token, now):
    pub.require_youtube_enabled()
    path = folder / "playlist.json"
    event, video = receipt["event_id"], receipt["video_id"]
    state.update(event_id=event, video_id=video, channel_id=pub.CHANNEL_ID, playlist_title=TITLE)
    try:
        client = pub.YouTube(pub.token_file(token))
        client.channel()
        detail = client.video(video)  # checks live channel and video ID
        pub.ready(detail)
        if detail["status"].get("privacyStatus") != "public" or detail["status"].get("publishAt"):
            raise pub.PublishIssue("video_no_longer_public", "deferred")
        playlist = playlist_id(client)
        if state.get("playlist_id") != playlist:
            state.pop("insert_pending", None)
            state["playlist_id"] = playlist
        item = membership(client, playlist, video)
        if not item:
            if state.get("insert_pending"):
                raise pub.PublishIssue("playlist_insert_unconfirmed", "deferred")
            state["insert_pending"] = True
            pub.atomic_json(path, state)
            body = {"snippet": {"playlistId": playlist, "resourceId": {"kind": "youtube#video", "videoId": video}}}
            try:
                client.json("POST", pub.API + "/playlistItems?part=snippet", body)
            except pub.PublishIssue as issue:
                # A definite rejection accepted no write. For a lost response,
                # subsequent runs reconcile by reading before any further write.
                if issue.http_code and 400 <= issue.http_code < 500 and issue.http_code != 408:
                    state.pop("insert_pending", None)
                raise
            item = membership(client, playlist, video)
            if not item:
                raise pub.PublishIssue("playlist_insert_unconfirmed", "deferred")
        state.update(status="verified", playlist_item_id=item, verified_at=datetime.fromtimestamp(now, timezone.utc).isoformat())
        for key in ("insert_pending", "retry_after", "reason"):
            state.pop(key, None)
    except pub.PublishIssue as issue:
        delay = 3600 if issue.reason in pub.QUOTA_ERRORS or issue.reason == "named_playlist_missing_or_ambiguous" else 900
        state.update(status="deferred", reason=issue.reason, retry_after=now + delay)
    pub.atomic_json(path, state)
    return state


def valid(receipt, folder):
    if not pub.valid_published_receipt(receipt):
        return False
    return folder.name == hashlib.sha256(receipt["event_id"].encode()).hexdigest()


def maintain(ledger=LEDGER, token=None):
    try:
        pub.require_youtube_enabled()
    except pub.PublishIssue as issue:
        return issue.result()
    now = time.time()
    for receipt_path in sorted(Path(ledger).glob("*/receipt.json")):
        folder = receipt_path.parent
        try:
            receipt = pub.read_json(receipt_path)
            if not valid(receipt, folder):
                continue
            with pub.event_lock(folder / "playlist.lock"):
                state_path = folder / "playlist.json"
                state = pub.read_json(state_path) if state_path.exists() else {}
                if state and (state.get("event_id"), state.get("video_id")) != (receipt["event_id"], receipt["video_id"]):
                    continue
                if state.get("status") == "verified" or state.get("retry_after", 0) > now:
                    continue
                return maintain_one(folder, receipt, state, token, now)
        except pub.PublishIssue:
            # Busy/incomplete events need not prevent other verified events from proceeding.
            continue
    return {"status": "idle"}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ledger-dir", type=Path, default=LEDGER)
    parser.add_argument("--token", type=Path)
    args = parser.parse_args()
    print(json.dumps(maintain(args.ledger_dir, args.token)))
