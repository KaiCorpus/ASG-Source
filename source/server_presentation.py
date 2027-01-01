"""Publication requirements for the English narrator and credited story photos."""

import hashlib
import json
import re
from server_voice import matches_profile


RENDERER_PROFILE = "credited-news-photos-v1"


def edition_digest(edition):
    record = json.dumps(edition, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(record.encode("utf-8")).hexdigest()


def photo_credits(photos):
    lines = []
    used = set()
    licenses = {}
    changes = {p["changes"] for p in photos}
    for photo in photos:
        if photo["source_url"] in used:
            continue
        used.add(photo["source_url"])
        licenses[photo["license_url"]] = photo["license"]
        credit = f'{photo["title"]} — {photo["author"]} ({photo["license"]})'
        if len(changes) > 1:
            credit += ". " + photo["changes"]
        lines.append(credit + "\n" + photo["source_url"])
    if len(changes) == 1:
        lines.append("Photo edits — " + next(iter(changes)))
    lines.extend(name + " — " + url for url, name in licenses.items())
    return "Photo credits\n" + "\n\n".join(lines)


def presentation_passed(edition, qc):
    """Older receipts remain valid, but a cached text-card master cannot be released."""
    voice = qc.get("voice_profile")
    photos = edition.get("photos")
    beats = edition.get("beats")
    description = edition.get("description")
    if (qc.get("renderer_profile") != RENDERER_PROFILE or qc.get("photo_credits_visible") is not True
            or qc.get("full_decode") is not True
            or not matches_profile(voice)
            or not isinstance(description, str) or not isinstance(beats, list)
            or not isinstance(photos, list) or len(photos) != len(beats)):
        return False
    required = ("title", "author", "license", "license_url", "source_url", "changes", "label", "sha256")
    if any(not isinstance(p, dict) or any(not isinstance(p.get(k), str) or not p[k].strip()
                                          for k in required) for p in photos):
        return False
    hashes = [p["sha256"] for p in photos]
    review = edition.get("photo_review", {})
    return (len(set(hashes)) >= 2 and all(re.fullmatch(r"[0-9a-f]{64}", h) for h in hashes)
            and isinstance(review, dict) and review.get("approved") is True
            and review.get("photo_sha256_by_beat") == hashes
            and qc.get("photo_count") == len(set(hashes)) and qc.get("photo_sha256_by_beat") == hashes
            and qc.get("verified_photo_frames") == len(hashes)
            and qc.get("edition_sha256") == edition_digest(edition)
            and photo_credits(photos) in description)
