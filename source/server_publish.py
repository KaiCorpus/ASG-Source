"""Private-first, resumable YouTube publisher for ASG."""

from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import os
import re
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from server_presentation import presentation_passed


CHANNEL_ID = 'REQUIRES_OWNER_CONFIG'
API = "https://www.googleapis.com/youtube/v3"
UPLOAD = "https://www.googleapis.com/upload/youtube/v3/videos?part=snippet,status&uploadType=resumable"
TOKEN_ENDPOINT = "https://oauth2.googleapis.com/token"
CHUNK = 4 * 1024 * 1024
HISTORY_TTL = 300
HISTORY_VERSION = 2
VIDEO_ID_RE = re.compile(r"[A-Za-z0-9_-]{11}")
CHANNEL_ID_RE = re.compile(r"UC[A-Za-z0-9_-]{22}")
QUOTA_ERRORS = {"quotaExceeded", "dailyLimitExceeded", "uploadLimitExceeded", "rateLimitExceeded", "userRateLimitExceeded"}


class PublishIssue(Exception):
    def __init__(self, reason, status="held", http_code=None):
        super().__init__(reason)
        self.reason, self.status, self.http_code = reason, status, http_code

    def result(self):
        return {"status": self.status, "reason": self.reason}


def require_youtube_enabled():
    """Require explicit operator opt-in and a configured channel before account access."""
    if os.environ.get("ATH_YOUTUBE_ENABLED") != "1":
        raise PublishIssue("youtube_disabled")
    if not isinstance(CHANNEL_ID, str) or not CHANNEL_ID_RE.fullmatch(CHANNEL_ID):
        raise PublishIssue("youtube_channel_unconfigured")


def require_eligibility_callback(callback):
    if not callable(callback):
        raise PublishIssue("publication_eligibility_required")


def require_current_eligibility(callback):
    require_eligibility_callback(callback)
    try:
        approved = callback()
    except PublishIssue:
        raise
    except Exception:
        raise PublishIssue("publication_eligibility_unavailable", "deferred") from None
    if approved is not True:
        raise PublishIssue("edition_no_longer_eligible")


def history_incomplete():
    raise PublishIssue("incomplete_channel_history", "deferred")


def valid_video_id(value):
    return isinstance(value, str) and VIDEO_ID_RE.fullmatch(value) is not None


def history_datetime(value):
    if not isinstance(value, str):
        history_incomplete()
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if result.utcoffset() is None:
            history_incomplete()
        return result
    except (ValueError, OverflowError):
        history_incomplete()


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def request(method, url, body=None, headers=None):
    """Return status, headers and JSON. Never expose the request URL or body in errors."""
    require_youtube_enabled()
    req = urllib.request.Request(url, method=method, data=body, headers=headers or {})
    try:
        try:
            response = urllib.request.build_opener(NoRedirect()).open(req, timeout=120)
        except urllib.error.HTTPError as error:
            response = error
        with response:
            code, hdr, raw = response.code, response.headers, response.read(512 * 1024)
    except (OSError, http.client.HTTPException):
        raise PublishIssue("network_error", "deferred") from None
    try:
        payload = json.loads(raw) if raw else {}
    except (ValueError, UnicodeError):
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    if code == 308 or 200 <= code < 300:
        return code, hdr, payload
    detail = payload.get("error")
    reason = detail if isinstance(detail, str) else None
    if isinstance(detail, dict):
        entries = detail.get("errors") or [{}]
        reason = entries[0].get("reason") if isinstance(entries[0], dict) else None
    # Report only API error identifiers. OAuth error_description can contain account details.
    if not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_]{0,63}", str(reason or "")):
        reason = f"http_{code}"
    delayed = code in {408, 429} or code >= 500 or reason in QUOTA_ERRORS
    raise PublishIssue(reason, "deferred" if delayed else "held", code)


def token_file(path=None):
    return Path(path or os.environ.get("ASG_YOUTUBE_TOKEN")
                or "~/.config/asg/youtube.json").expanduser()


def token_revision(path):
    try:
        return path.stat().st_mtime_ns
    except OSError:
        return None


class YouTube:
    def __init__(self, path):
        require_youtube_enabled()
        try:
            config = json.loads(path.read_text(encoding="utf-8-sig"))
            form = {key: config[key] for key in ("client_id", "client_secret", "refresh_token")}
            if not all(isinstance(value, str) and value for value in form.values()):
                raise ValueError
        except (OSError, ValueError, TypeError, KeyError):
            raise PublishIssue("missing_or_incomplete_youtube_token") from None
        form["grant_type"] = "refresh_token"
        _, _, result = request("POST", TOKEN_ENDPOINT, urllib.parse.urlencode(form).encode(),
                               {"Content-Type": "application/x-www-form-urlencoded"})
        if not result.get("access_token"):
            raise PublishIssue("missing_access_token")
        if result.get("scope"):
            can_publish = {"https://www.googleapis.com/auth/" + scope for scope in
                           ("youtube", "youtube.force-ssl", "youtubepartner")}
            if not can_publish.intersection(result["scope"].split()):
                raise PublishIssue("insufficient_scope_for_publication")
        self.auth = {"Authorization": "Bearer " + result["access_token"]}

    def json(self, method, url, body=None, headers=None):
        require_youtube_enabled()
        hdr = {**self.auth, **(headers or {})}
        data = None
        if body is not None:
            hdr["Content-Type"] = "application/json; charset=utf-8"
            data = json.dumps(body).encode()
        return request(method, url, data, hdr)

    def channel(self):
        _, _, page = self.json("GET", API + "/channels?part=id,snippet,contentDetails&mine=true")
        rows = page.get("items") if isinstance(page, dict) else None
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise PublishIssue("incomplete_channel_response", "deferred")
        if len(rows) != 1 or rows[0].get("id") != CHANNEL_ID:
            raise PublishIssue("wrong_youtube_channel")
        details, snippet = rows[0].get("contentDetails", {}), rows[0].get("snippet", {})
        related = details.get("relatedPlaylists", {}) if isinstance(details, dict) else None
        if not isinstance(related, dict) or not isinstance(snippet, dict):
            raise PublishIssue("incomplete_channel_response", "deferred")
        self.uploads_playlist = related.get("uploads")
        if self.uploads_playlist is not None and not isinstance(self.uploads_playlist, str):
            raise PublishIssue("incomplete_channel_response", "deferred")
        return {"channel_id": CHANNEL_ID, "handle": snippet.get("customUrl", "")}

    def public_history(self, at):
        """Validate every ID and detail in up to 100 latest upload entries or defer."""
        if not isinstance(at, datetime) or at.utcoffset() is None:
            history_incomplete()
        if not isinstance(getattr(self, "uploads_playlist", None), str) or not self.uploads_playlist:
            raise PublishIssue("missing_channel_uploads_playlist", "deferred")
        rows, token = {}, None
        seen_ids, seen_tokens = set(), set()
        for _ in range(2):
            params = {"part": "contentDetails", "playlistId": self.uploads_playlist, "maxResults": 50}
            if token is not None:
                params["pageToken"] = token
            _, _, page = self.json("GET", API + "/playlistItems?" + urllib.parse.urlencode(params))
            items = page.get("items") if isinstance(page, dict) else None
            if not isinstance(items, list) or len(items) > 50 or (token is not None and not items):
                history_incomplete()
            ids = set()
            for item in items:
                content = item.get("contentDetails") if isinstance(item, dict) else None
                vid = content.get("videoId") if isinstance(content, dict) else None
                if not valid_video_id(vid) or vid in ids or vid in seen_ids:
                    history_incomplete()
                ids.add(vid)
            seen_ids.update(ids)
            if "nextPageToken" in page:
                next_token = page["nextPageToken"]
                if (not isinstance(next_token, str) or not next_token.strip()
                        or next_token in seen_tokens or len(items) != 50):
                    history_incomplete()
                seen_tokens.add(next_token)
            else:
                next_token = None
            if ids:
                params = {"part": "snippet,status", "id": ",".join(sorted(ids))}
                _, _, detail = self.json("GET", API + "/videos?" + urllib.parse.urlencode(params))
                details = detail.get("items") if isinstance(detail, dict) else None
                if not isinstance(details, list) or len(details) != len(ids):
                    history_incomplete()
                verified_ids = set()
                for video in details:
                    if not isinstance(video, dict):
                        history_incomplete()
                    vid, snippet, status = video.get("id"), video.get("snippet"), video.get("status")
                    if (not valid_video_id(vid) or vid not in ids or vid in verified_ids
                            or not isinstance(snippet, dict) or not isinstance(status, dict)
                            or snippet.get("channelId") != CHANNEL_ID):
                        history_incomplete()
                    verified_ids.add(vid)
                    privacy = status.get("privacyStatus")
                    live = snippet.get("liveBroadcastContent", "none")
                    if (not isinstance(privacy, str) or privacy not in {"public", "private", "unlisted"}
                            or not isinstance(live, str) or live not in {"none", "live", "upcoming"}):
                        history_incomplete()
                    scheduled = status.get("publishAt")
                    scheduled_at = history_datetime(scheduled) if scheduled is not None else None
                    if privacy != "public" or live == "upcoming":
                        continue
                    published = history_datetime(snippet.get("publishedAt"))
                    if published > at or (scheduled_at is not None and scheduled_at > at):
                        continue
                    title = snippet.get("title")
                    if not isinstance(title, str) or not title.strip():
                        history_incomplete()
                    rows[vid] = {"video_id": vid, "channel_id": CHANNEL_ID, "title": title,
                                 "published_at": published.isoformat(), "privacy_status": "public"}
                if verified_ids != ids:
                    history_incomplete()
            token = next_token
            if token is None:
                break
        return list(rows.values())

    def start(self, metadata, size):
        code, headers, _ = self.json("POST", UPLOAD, metadata,
                                     {"X-Upload-Content-Type": "video/mp4", "X-Upload-Content-Length": str(size)})
        if code not in {200, 201} or not headers.get("Location"):
            raise PublishIssue("missing_upload_session", "deferred")
        return checked_session(headers["Location"])

    def transfer(self, session, data, content_range):
        require_youtube_enabled()
        return request("PUT", checked_session(session), data, {
            **self.auth, "Content-Type": "video/mp4", "Content-Length": str(len(data)), "Content-Range": content_range,
        })

    def video(self, video_id):
        query = urllib.parse.urlencode({"part": "snippet,status,processingDetails", "id": video_id})
        _, _, result = self.json("GET", API + "/videos?" + query)
        rows = result.get("items") if isinstance(result, dict) else None
        if not isinstance(rows, list):
            raise PublishIssue("incomplete_video_response", "deferred")
        if not rows:
            raise PublishIssue("video_not_visible_to_api", "deferred")
        if len(rows) != 1 or not isinstance(rows[0], dict) or not isinstance(rows[0].get("snippet"), dict):
            raise PublishIssue("incomplete_video_response", "deferred")
        row = rows[0]
        if not valid_video_id(video_id) or row.get("id") != video_id or row["snippet"].get("channelId") != CHANNEL_ID:
            raise PublishIssue("wrong_video_or_channel")
        return row

    def make_public(self, video_id, synthetic, previous, *, before_public=None):
        require_youtube_enabled()
        require_current_eligibility(before_public)
        # Preserve the video's editable status settings across a part-replacing PUT.
        status = {key: previous[key] for key in ("license", "embeddable", "publicStatsViewable") if key in previous}
        status.update(privacyStatus="public", selfDeclaredMadeForKids=False, containsSyntheticMedia=synthetic)
        _, _, result = self.json("PUT", API + "/videos?part=status", {"id": video_id, "status": status})
        return result.get("status", {}).get("privacyStatus")


def checked_session(url):
    parsed = urllib.parse.urlsplit(url)
    if (parsed.scheme != "https" or parsed.netloc not in {"www.googleapis.com", "youtube.googleapis.com",
                                                          "content.googleapis.com"}
            or not parsed.path.startswith("/upload/youtube/")):
        raise PublishIssue("invalid_upload_session_origin")
    return url


def atomic_json(path, value):
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
        try:
            json.dump(value, f, ensure_ascii=False, indent=2)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        except BaseException:
            f.close()
            tmp.unlink(missing_ok=True)
            raise
    try:
        os.replace(tmp, path)
        if os.name == "posix":
            fd = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
    finally:
        tmp.unlink(missing_ok=True)


def read_json(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except (OSError, ValueError):
        pass
    raise PublishIssue("unreadable_" + path.stem)


@contextmanager
def event_lock(path):
    with path.open("a+b") as lock:
        try:
            if os.name == "nt":
                import msvcrt
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise PublishIssue("event_busy", "deferred") from None
        yield


def file_hash(stream):
    digest = hashlib.sha256()
    stream.seek(0)
    for chunk in iter(lambda: stream.read(1024 * 1024), b""):
        digest.update(chunk)
    stream.seek(0)
    return digest.hexdigest()


def metadata_for(edition):
    snippet = {key: edition.get(key) for key in ("title", "description")}
    tags = edition.get("tags", [])
    synthetic = edition.get("contains_synthetic_media", True)
    if (not all(isinstance(s, str) and s.strip() and "<" not in s and ">" not in s for s in snippet.values())
            or len(snippet["title"]) > 100 or len(snippet["description"].encode()) > 5000
            or not isinstance(tags, list) or not all(isinstance(tag, str) for tag in tags)
            or type(synthetic) is not bool):
        raise PublishIssue("invalid_edition_metadata")
    snippet.update(categoryId="25", defaultLanguage="en", defaultAudioLanguage="en", tags=tags)
    return {"snippet": snippet, "status": {"privacyStatus": "private", "selfDeclaredMadeForKids": False,
                                          "containsSyntheticMedia": synthetic}}


def resume(client, media, state, journal, metadata):
    size = os.fstat(media.fileno()).st_size
    if "session" not in state:
        state["session"] = client.start(metadata, size)
        atomic_json(journal, state)  # No media bytes have been sent yet.
    try:
        reply = client.transfer(state["session"], b"", f"bytes */{size}")
        last_offset = -1
        while reply[0] == 308:
            hdr = reply[1]
            if hdr.get("Retry-After"):
                raise PublishIssue("upload_retry_after", "deferred")
            match = re.fullmatch(r"bytes=0-(\d+)", hdr.get("Range", ""))
            if "Range" in hdr and not match:
                raise PublishIssue("invalid_remote_upload_range")
            offset = int(match.group(1)) + 1 if match else 0
            if offset <= last_offset or offset >= size:
                raise PublishIssue("upload_progress_pending", "deferred")
            last_offset = offset
            media.seek(offset)
            chunk = media.read(min(CHUNK, size - offset))
            if not chunk:
                raise PublishIssue("render_changed_during_upload")
            end = offset + len(chunk) - 1
            if end == size - 1 and not state.get("final_chunk_attempted"):
                state["final_chunk_attempted"] = True
                atomic_json(journal, state)
            reply = client.transfer(state["session"], chunk, f"bytes {offset}-{end}/{size}")
    except PublishIssue as issue:
        if issue.http_code in {404, 410}:
            if state.get("final_chunk_attempted"):
                raise PublishIssue("expired_session_requires_video_reconciliation") from None
            del state["session"]
            atomic_json(journal, state)
            raise PublishIssue("expired_incomplete_session", "deferred") from None
        raise
    video_id = reply[2].get("id")
    if reply[0] not in {200, 201} or not valid_video_id(video_id):
        raise PublishIssue("final_upload_response_missing_video_id", "deferred")
    state["video_id"] = video_id
    del state["session"]
    atomic_json(journal, state)


def ready(video):
    if not isinstance(video, dict) or not isinstance(video.get("status"), dict):
        raise PublishIssue("incomplete_video_response", "deferred")
    details = video.get("processingDetails", {})
    if not isinstance(details, dict):
        raise PublishIssue("incomplete_video_response", "deferred")
    status = video["status"].get("uploadStatus")
    processing = details.get("processingStatus")
    if (status is not None and not isinstance(status, str)) or (processing is not None and not isinstance(processing, str)):
        raise PublishIssue("incomplete_video_response", "deferred")
    if status in {"failed", "rejected", "deleted"} or processing in {"failed", "terminated"}:
        raise PublishIssue("video_processing_failed")
    if processing != "succeeded" or status != "processed":
        raise PublishIssue("video_processing", "deferred")


def valid_published_receipt(receipt, *, event_id=None, title=None, at=None):
    """Validate a public-history receipt before reusing it; not a live account observation."""
    if not isinstance(receipt, dict):
        return False
    vid, event, saved_title = receipt.get("video_id"), receipt.get("event_id"), receipt.get("title")
    if (receipt.get("status") != "published" or receipt.get("privacy_status") != "public"
            or receipt.get("channel_id") != CHANNEL_ID or not valid_video_id(vid)
            or receipt.get("url") != "https://www.youtube.com/watch?v=" + vid
            or not isinstance(event, str) or not event.strip()
            or (event_id is not None and event != event_id)
            or not isinstance(saved_title, str) or not saved_title.strip()
            or (title is not None and saved_title != title)):
        return False
    try:
        published = history_datetime(receipt.get("published_at"))
        verified = history_datetime(receipt.get("verified_at"))
        at = at if at is not None else datetime.now(timezone.utc)
        return isinstance(at, datetime) and at.utcoffset() is not None and published <= verified <= at
    except (PublishIssue, TypeError, ValueError):
        return False


def _publish(job_dir, ledger_dir, path, before_public=None):
    require_youtube_enabled()
    require_current_eligibility(before_public)
    path = token_file(path)
    edition = read_json(job_dir / "edition.json")
    event_id = edition.get("event_id")
    if not isinstance(event_id, str) or not event_id.strip():
        raise PublishIssue("missing_event_id")
    event_dir = ledger_dir / hashlib.sha256(event_id.encode()).hexdigest()
    event_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    journal, receipt = event_dir / "upload.json", event_dir / "receipt.json"
    with event_lock(event_dir / "lock"):
        if receipt.exists():
            result = read_json(receipt)
            if not valid_published_receipt(result, event_id=event_id, title=edition.get("title")):
                raise PublishIssue("invalid_published_receipt")
            atomic_json(job_dir / "receipt.json", result)
            return result
        qc = read_json(job_dir / "qc.json")
        metadata = metadata_for(edition)
        if qc.get("status") != "PASS" or qc.get("event_id") != event_id:
            raise PublishIssue("qc_not_passed")
        if not presentation_passed(edition, qc):
            raise PublishIssue("voice_or_photo_qc_missing")
        media_path = job_dir / "final.mp4"
        if not media_path.is_file():
            raise PublishIssue("missing_render")
        with media_path.open("rb") as media:
            digest = file_hash(media)
            if digest != qc.get("sha256") or not os.fstat(media.fileno()).st_size:
                raise PublishIssue("qc_media_hash_mismatch")
            intent = {"event_id": event_id, "sha256": digest, "channel_id": CHANNEL_ID, "metadata": metadata}
            state = read_json(journal) if journal.exists() else intent.copy()
            if any(state.get(k) != v for k, v in intent.items()):
                raise PublishIssue("existing_upload_differs_from_job")
            if state.get("hold"):
                raise PublishIssue(state["hold"])
            pause = ledger_dir / "api_pause.json"
            if pause.exists():
                saved = read_json(pause)
                if saved.get("token_revision") == token_revision(path) and saved.get("until", 0) > time.time():
                    return {"status": saved["status"], "reason": saved["reason"]}
            client = YouTube(path)
            client.channel()
            if not journal.exists():
                atomic_json(journal, state)
            try:
                if not state.get("video_id"):
                    resume(client, media, state, journal, metadata)
                video_id = state["video_id"]
                video = client.video(video_id)
                ready(video)
                if video["status"].get("privacyStatus") != "public":
                    if video["status"].get("privacyStatus") != "private":
                        raise PublishIssue("unexpected_video_visibility")
                    if state.get("visibility_acknowledged_at"):
                        if time.time() - state["visibility_acknowledged_at"] < 600:
                            raise PublishIssue("public_visibility_pending", "deferred")
                        raise PublishIssue("youtube_did_not_allow_public_visibility")
                    if file_hash(media) != digest:
                        raise PublishIssue("render_changed_during_upload")
                    # This check deliberately remains here even if the API client is substituted.
                    require_youtube_enabled()
                    require_current_eligibility(before_public)
                    state["public_intent"] = True
                    atomic_json(journal, state)
                    acknowledged_privacy = client.make_public(video_id, metadata["status"]["containsSyntheticMedia"], video["status"], before_public=before_public)
                    state["visibility_acknowledged_at"] = time.time()
                    atomic_json(journal, state)
                    video = client.video(video_id)
                    ready(video)
                    if video["status"].get("privacyStatus") != "public":
                        if acknowledged_privacy == "private":
                            raise PublishIssue("youtube_did_not_allow_public_visibility")
                        raise PublishIssue("public_visibility_pending", "deferred")
                if not state.get("public_intent"):
                    raise PublishIssue("unexpected_public_video")
            except PublishIssue as issue:
                if issue.reason in {"expired_session_requires_video_reconciliation", "video_processing_failed",
                                    "youtube_did_not_allow_public_visibility", "unexpected_public_video"}:
                    state["hold"] = issue.reason
                    atomic_json(journal, state)
                raise
            published = video.get("snippet", {}).get("publishedAt")
            if not published:
                raise PublishIssue("missing_youtube_publication_time", "deferred")
            result = {"status": "published", "privacy_status": "public", "channel_id": CHANNEL_ID,
                      "event_id": event_id, "title": edition["title"], "video_id": video_id,
                      "url": "https://www.youtube.com/watch?v=" + video_id, "published_at": published,
                      "verified_at": datetime.now(timezone.utc).isoformat()}
            if not valid_published_receipt(result, event_id=event_id, title=edition.get("title")):
                raise PublishIssue("invalid_published_receipt", "deferred")
            atomic_json(receipt, result)
            atomic_json(job_dir / "receipt.json", result)
            return result


def publish_job(job_dir: Path, *, ledger_dir: Path, token_path=None, before_public=None) -> dict:
    ledger = Path(ledger_dir)
    try:
        require_youtube_enabled()
        require_eligibility_callback(before_public)
    except PublishIssue as issue:
        return issue.result()
    try:
        return _publish(Path(job_dir), ledger, token_path, before_public)
    except PublishIssue as issue:
        if issue.reason in QUOTA_ERRORS or issue.reason == "invalid_grant" or issue.http_code == 429:
            # A quota limit or revoked refresh token affects all editions on this channel.
            wait = 86400 if issue.reason == "invalid_grant" else 3600
            ledger.mkdir(mode=0o700, parents=True, exist_ok=True)
            atomic_json(ledger / "api_pause.json", {**issue.result(), "until": time.time() + wait,
                                                   "token_revision": token_revision(token_file(token_path))})
        return issue.result()


def cached_channel_history(path, at):
    """Use only a recent, complete-history format observation of this channel."""
    try:
        snapshot = json.loads(Path(path).read_text(encoding="utf-8"))
        if not isinstance(snapshot, dict) or type(snapshot.get("history_version")) is not int or snapshot["history_version"] != HISTORY_VERSION:
            return None
        if not isinstance(at, datetime) or at.utcoffset() is None:
            return None
        age = (at - history_datetime(snapshot["checked_at"])).total_seconds()
        rows = snapshot["videos"]
        if snapshot["channel_id"] != CHANNEL_ID or not 0 <= age < HISTORY_TTL or not isinstance(rows, list) or len(rows) > 100:
            return None
        seen = set()
        for row in rows:
            if (not isinstance(row, dict) or not valid_video_id(row.get("video_id"))
                    or row["video_id"] in seen or row.get("channel_id") != CHANNEL_ID
                    or row.get("privacy_status") != "public" or not isinstance(row.get("title"), str)
                    or not row["title"].strip() or history_datetime(row.get("published_at")) > at):
                return None
            seen.add(row["video_id"])
        return rows
    except (OSError, ValueError, KeyError, TypeError, PublishIssue):
        return None

def preflight(token_path=None, *, history_path=None, at=None):
    try:
        require_youtube_enabled()
        client = YouTube(token_file(token_path))
        account = client.channel()
        if history_path is not None:
            at = at or datetime.now(timezone.utc)
            if cached_channel_history(history_path, at) is None:
                rows = client.public_history(at)
                atomic_json(history_path, {"history_version": HISTORY_VERSION, "channel_id": CHANNEL_ID, "checked_at": at.isoformat(), "videos": rows})
        return account
    except PublishIssue as issue:
        return issue.result()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("job_dir", type=Path, nargs="?")
    parser.add_argument("--ledger-dir", type=Path)
    parser.add_argument("--token", type=Path)
    parser.add_argument("--preflight", action="store_true")
    args = parser.parse_args()
    if args.preflight:
        result = preflight(args.token)
    elif args.job_dir and args.ledger_dir:
        result = publish_job(args.job_dir, ledger_dir=args.ledger_dir, token_path=args.token)
    else:
        parser.error("provide JOB_DIR and --ledger-dir or use --preflight")
    print(json.dumps(result, ensure_ascii=False))
    return 1 if result.get("status") in {"deferred", "held"} else 0


if __name__ == "__main__":
    raise SystemExit(main())
