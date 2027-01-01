"""Select and verify real, licensed illustrative photographs for one English edition."""
from __future__ import annotations

import hashlib
import html
import io
import json
import os
from pathlib import Path
import re
import tempfile
from urllib.error import URLError
from urllib.parse import unquote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from PIL import Image, ImageOps


class PhotoHold(ValueError):
    """No complete, sufficiently varied set of relevant pictures was verified."""


API = "https://commons.wikimedia.org/w/api.php"
MEDIA_HOSTS = {"upload.wikimedia.org", "thumb.wikimedia.org"}
CHANGES = "Cropped, resized and overlaid with editorial graphics."
MAX_BYTES = 12_000_000
STOP = set("the and from with over under after before news about have this that file files photo photos "
           "image credit official exterior building interior illustration aerial view seen amid calls "
           "says photo photograph meeting public other early general national".split())
EXCLUDED = re.compile(r"\b(?:bloodied|graphic injury|corpse|dead body|decapitated|wounded victim|pornographic|"
                      r"nude|mugshot|AI.generated|artificially generated|computer.generated|photomontage|"
                      r"oil painting|digital artwork|artist.s impression|cartoon|logo|screenshot)\b", re.I)


def text(value):
    return " ".join(html.unescape(re.sub(r"<[^>]{0,1500}>", " ", str(value or ""))).split())


def words(value):
    return {part for part in re.findall(r"[^\W_]+", value.casefold()) if len(part) > 2 and part not in STOP}


def https_url(url, hosts):
    try:
        parts = urlsplit(url)
        return (parts.scheme == "https" and parts.hostname in hosts and not parts.username
                and not parts.password and parts.port in (None, 443))
    except (TypeError, ValueError):
        return False


def file_page(url):
    return (https_url(url, {"commons.wikimedia.org"}) and
            unquote(urlsplit(url).path).startswith("/wiki/File:"))


def reviewed_contact_url(value):
    # Syntax-only validation; deployment owners must review the actual public page.
    try:
        parts = urlsplit(value)
        host = parts.hostname or ""
        labels = host.split(".")
        if (value and all(33 <= ord(c) <= 126 and c not in '"<>\\' for c in value)
                and parts.scheme == "https" and parts.username is None and parts.password is None
                and parts.netloc.lower() in (host, host + ":443")
                and "{" not in value and "}" not in value
                and parts.port in (None, 443) and not parts.fragment
                and len(labels) >= 2 and all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?", part) for part in labels)
                and re.fullmatch(r"[a-z]{2,63}", labels[-1])
                and labels[-1] not in {"localhost", "local", "invalid", "test", "example"}
                and not any(host == domain or host.endswith("." + domain) for domain in
                            ("example.com", "example.net", "example.org"))):
            return value
    except ValueError:
        pass
    raise ValueError("Configure a reviewed HTTPS photo contact URL before remote photo retrieval.")


def photo_user_agent():
    contact = reviewed_contact_url(os.environ.get("ATH_PHOTO_CONTACT_URL", ""))
    return f"ASG/1.0 (+{contact})"


def read_url(url, hosts, limit):
    class RestrictedRedirect(HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            if not https_url(newurl, hosts):
                raise ValueError("Unexpected image catalog redirect")
            return super().redirect_request(req, fp, code, msg, headers, newurl)

    if not https_url(url, hosts):
        raise ValueError("Unexpected photo host")
    agent = photo_user_agent()
    if os.environ.get("ATH_REMOTE_PHOTOS_ENABLED") != "1":
        raise ValueError("Remote photo retrieval is disabled")
    request = Request(url, headers={"User-Agent": agent})
    with build_opener(RestrictedRedirect()).open(request, timeout=8) as response:
        if int(response.headers.get("Content-Length") or 0) > limit:
            raise ValueError("Photo response exceeds size limit")
        data = response.read(limit + 1)
    if len(data) > limit:
        raise ValueError("Photo response exceeds size limit")
    return data


def rights(name, url):
    """Use only explicit commercial/adaptation permissions from the file's own metadata."""
    name, url = text(name), text(url)
    url = re.sub(r"^http://creativecommons\.org/", "https://creativecommons.org/", url).rstrip("/")
    if name.casefold() in {"public domain", "pd"}:
        mark = "https://creativecommons.org/publicdomain/mark/1.0"
        return ("Public domain", mark + "/") if url in ("", mark) else None
    if name.upper() in {"CC0", "CC0 1.0"}:
        zero = "https://creativecommons.org/publicdomain/zero/1.0"
        return ("CC0 1.0", zero + "/") if url in ("", zero) else None
    match = re.fullmatch(r"CC BY (1\.0|2\.0|2\.5|3\.0|4\.0)", name, re.I)
    if not match:
        return None
    path = "/licenses/by/" + match[1]
    if not url:
        return "CC BY " + match[1], "https://creativecommons.org" + path + "/"
    if not https_url(url, {"creativecommons.org"}) or not re.fullmatch(
            re.escape(path) + r"(?:/[a-z]{2})?/?", urlsplit(url).path):
        return None
    return "CC BY " + match[1], url.rstrip("/") + "/"


def candidate(title, description, author, license_name, license_url, source, **location):
    title = text(title).removeprefix("File:").replace("_", " ").strip()
    author, description = text(author), text(description)
    license_terms = rights(license_name, license_url)
    if (not title or len(title) > 350 or not author or len(author) > 450 or not file_page(source)
            or not license_terms or EXCLUDED.search(title + " " + description[:800])):
        return None
    return dict(title=title, description=description[:440], author=author, license=license_terms[0],
                license_url=license_terms[1], source_url=source, **location)


def archive_photos(root):
    # Only trust explicit credit catalogs shipped with the original edition, never previews or screenshots.
    for photo_dir in sorted(root.glob("*/source-project/assets/photos")):
        catalogs = [photo_dir / "credits.json", photo_dir / "credits-extra.json",
                    photo_dir.parent / "photo-credits.json", photo_dir.parent / "photo-meta.json",
                    photo_dir.parent / "commons-selected.json"]
        for catalog in catalogs:
            if not catalog.is_file() or catalog.stat().st_size > 1_500_000:
                continue
            try:
                rows = json.loads(catalog.read_text(encoding="utf-8-sig"))
                if isinstance(rows, dict):
                    rows = rows.get("photos", rows)
                if isinstance(rows, dict):
                    rows = [dict(value, file=key) for key, value in rows.items() if isinstance(value, dict)]
                if not isinstance(rows, list):
                    continue
                for row in rows:
                    if not isinstance(row, dict):
                        continue
                    name = str(row.get("asset") or row.get("file") or "")
                    path = (photo_dir / Path(name.replace("\\", "/")).name).resolve()
                    if (path.parent != photo_dir.resolve() or path.suffix.lower() not in {".jpg", ".jpeg", ".png", ".webp"}
                            or not path.is_file() or not 0 < path.stat().st_size <= MAX_BYTES):
                        continue
                    page = (row.get("source_url") or row.get("descriptionurl") or row.get("description_url")
                            or row.get("page") or row.get("url"))
                    if not file_page(page):
                        continue
                    file_title = unquote(urlsplit(page).path).removeprefix("/wiki/File:").replace("_", " ")
                    item = candidate(row.get("title") or row.get("commons_title") or row.get("subject") or file_title,
                                     row.get("description") or row.get("subject"),
                                     row.get("author") or row.get("artist") or row.get("author_html"),
                                     row.get("license"), row.get("license_url"), page, local=path)
                    if item:
                        yield item
            except (OSError, ValueError, UnicodeError):
                continue


def commons_photos(phrase):
    params = dict(action="query", generator="search", gsrnamespace=6, gsrlimit=16,
                  gsrsearch="filetype:bitmap " + phrase, prop="imageinfo",
                  iiprop="url|extmetadata|size|mime", iiurlwidth=1280, iiextmetadatalanguage="en",
                  iiextmetadatafilter="Artist|Attribution|LicenseShortName|LicenseUrl|ImageDescription|Restrictions",
                  format="json", formatversion=2)
    data = json.loads(read_url(API + "?" + urlencode(params), {"commons.wikimedia.org"}, 1_500_000))
    if "error" in data:
        raise OSError("Wikimedia Commons search unavailable")
    for page in sorted(data.get("query", {}).get("pages", []), key=lambda p: p.get("index", 100)):
        info = (page.get("imageinfo") or [{}])[0]
        if (info.get("mime") != "image/jpeg" or min(info.get("width", 0), info.get("height", 0)) < 420):
            continue
        meta = {k: v.get("value") for k, v in info.get("extmetadata", {}).items() if isinstance(v, dict)}
        if text(meta.get("Restrictions")):
            continue
        url = info.get("thumburl") or info.get("url") or ""
        if not https_url(url, MEDIA_HOSTS):
            continue
        item = candidate(page.get("title"), meta.get("ImageDescription"), meta.get("Attribution") or meta.get("Artist"),
                         meta.get("LicenseShortName"), meta.get("LicenseUrl"), info.get("descriptionurl"), remote=url)
        if item:
            yield item


def write_jpeg(item, folder):
    data = item["local"].read_bytes() if "local" in item else read_url(item["remote"], MEDIA_HOSTS, MAX_BYTES)
    if len(data) > MAX_BYTES:
        raise ValueError("Photo is too large")
    with Image.open(io.BytesIO(data), formats=["JPEG", "PNG", "WEBP"]) as incoming:
        w, h = incoming.size
        if min(w, h) < 320 or w * h > 36_000_000 or max(w, h) > 16000 or getattr(incoming, "n_frames", 1) != 1:
            raise ValueError("Unusable photo dimensions")
        incoming.draft("RGB", (1920, 1920))
        photo = ImageOps.exif_transpose(incoming).convert("RGB")
        photo.thumbnail((1920, 1920), Image.Resampling.LANCZOS)
        encoded = io.BytesIO()
        photo.save(encoded, format="JPEG", quality=89, optimize=True)
    jpeg = encoded.getvalue()
    digest = hashlib.sha256(jpeg).hexdigest()
    filename = digest + ".jpg"
    with tempfile.NamedTemporaryFile(dir=folder, delete=False) as temp:
        temp.write(jpeg)
    Path(temp.name).replace(folder / filename)
    return {"file": "photos/" + filename, "sha256": digest, "changes": CHANGES,
            **{key: item[key] for key in ("title", "author", "license", "license_url", "source_url")}}


def schema(**fields):
    return {"type": "object", "properties": fields, "required": list(fields), "additionalProperties": False}


STRING = {"type": "string"}
STRINGS = {"type": "array", "items": STRING}
SUBJECTS = schema(queries=STRINGS, alternatives=STRINGS)
SELECTION = schema(suitable={"type": "boolean"}, shots={"type": "array", "items": schema(photo_id=STRING, subject=STRING)})


def grounded_caption(proposed, title):
    """Captions use an actual phrase in the *file's* title, including for cropped file versions."""
    title = re.sub(r"\.(?:jpe?g|png|webp|tiff?)$", "", title, flags=re.I)
    caption = text(proposed)
    phrase = " ".join(re.findall(r"[^\W_]+", caption.casefold()))
    full_title = " ".join(re.findall(r"[^\W_]+", title.casefold()))
    if not 2 <= len(caption) <= 55 or not words(caption) or not phrase or f" {phrase} " not in f" {full_title} ":
        raise PhotoHold("Photo caption must identify the pictured subject in the source file's title")
    return caption


def prepare_photos(job, edition, editor, *, feedback=None):
    story = {"title": edition["title"], "beats": [{k:beat[k] for k in ("heading", "narration")}
                                                  for beat in edition["beats"]]}
    if feedback:
        story["previous_visual_review"] = json.dumps(feedback, ensure_ascii=False)[:6500]
    plan = editor("Read every beat in order. Propose up to 7 distinct, concise Commons image searches covering the "
                   "concrete subjects across the whole edition, including changes in the later beats. Where another "
                   "country, government, official or vehicle becomes the focus, allocate a search specifically for "
                   "that entity when it is the focus (e.g. a trade partner's named port or the supplier's aircraft). "
                   "One photo of the lead politician or a generic port cannot stand in for several different partners. "
                   "For parliamentary, interview, statement or diplomatic stories prioritize the actual named public "
                   "figures and institutional venues established in the story. Include the named speakers’ public "
                   "portraits and a current exterior of the named institution, using common alternative spellings of "
                   "the figures’ names. These subjects often have documented public-domain or CC BY photographs. "
                   "Where no photo can show a promise, proposed inquiry, unconfirmed meeting or future event, "
                   "search for the official who made the statement, not an agency, meeting site or event crowd "
                   "that the reporting did not identify. A distant file photograph of a past cabinet is not a new cabinet. "
                   "Use only 2–5 distinctive words per query. Do not append 'official photo' or long descriptive "
                   "phrases. For each query provide an alternative at the same index for when that exact photo "
                   "is unavailable, e.g. a recognizable landmark of that partner, alternate place name or wider "
                   "geographic view (Beijing skyline, Indian Parliament, Mumbai port). Use different words. "
                   "Use named public institutions, landmarks, places, public figures in official settings or industry "
                   "subjects explicitly relevant to the narration. Include an unambiguous city, person or country "
                   "when applicable. Search for stable reference photos, not alleged acts, victims, private persons, "
                   "children or an image of the developing event. No queries about a specific journalist or outlet. "
                   "When a previous visual review is provided, address its concerns with new illustration subjects.",
                   story, SUBJECTS)
    def safe_phrase(term):
        return isinstance(term, str) and 3 <= len(term.strip()) <= 75 and re.fullmatch(r"[\w .,\-'’]+", term)

    queries = {}
    backups = plan.get("alternatives", [])
    for index, phrase in enumerate(plan.get("queries", [])[:7]):
        if safe_phrase(phrase):
            fallback = backups[index] if index < len(backups) and safe_phrase(backups[index]) else ""
            queries[phrase.strip()] = fallback.strip()
    if not queries:
        raise PhotoHold("No grounded illustration subjects for this edition")
    subjects = words(" ".join([*queries, *queries.values()]))
    root = Path(os.environ.get("ATH_PHOTO_ARCHIVE", str(Path.home()/".local/share/asg/library/outputs")))
    archived = sorted(archive_photos(root),
                      key=lambda p: len(subjects & words(p["title"]+" "+p["description"])), reverse=True)
    candidates = [p for p in archived if subjects & words(p["title"]+" "+p["description"])][:24]
    catalog_available = False
    for primary, alternative in queries.items():
        for phrase in dict.fromkeys([primary, alternative]):
            if not phrase:
                continue
            try:
                found = list(commons_photos(phrase))
                candidates.extend(found[:8])
                catalog_available = True
                if len(found) >= 3:
                    break
            except (OSError, ValueError):
                continue
    unique = {}
    for p in candidates:
        key = unquote(urlsplit(p["source_url"]).path).replace(" ", "_")
        if key not in unique:
            unique[key] = p
    available = {f"P{i}": p for i,p in enumerate(unique.values(), start=1)}
    if len(available) < 2 and not catalog_available:
        raise OSError("Public photo catalog unavailable; insufficient licensed archive images for this edition")

    folder = Path(job) / "photos"
    folder.mkdir(exist_ok=True)
    cached = {}
    download_failed = False
    for _ in range(2):
        if len(available) < 2:
            break
        options = [{"id": k, "title":p["title"], "description":p["description"],
                    "from_edition_archive":"local" in p} for k,p in available.items()]
        choice = editor("Choose one illustrative file photograph per narration beat, exactly in beat order. "
                        "Aim for 3 to 7 different photographs, as many as needed to give changes of subject a meaningful shot. "
                        "Two are sufficient only for a genuinely narrow story where both subjects recur. "
                        "Pick an image of the corresponding country/institution/aircraft/person for concrete beats about "
                        "a different partner, venue or procurement decision. Do not keep a generic port or politician "
                        "across unrelated beats. A purposeful repeat is fine when the same subject continues. Be strict about place "
                        "and agency: the picture must depict a named or unambiguously established participant, institution, "
                        "venue or concrete subject appropriate to THIS sentence. For a promise or proposal, show the "
                        "person who made it; for a protest call, show its caller. Reuse their accurately labeled portrait "
                        "even over adjacent beats. Never substitute a possible investigating agency or demonstration "
                        "site when none is established. A landmark or a tourist landscape is not an illustration of a "
                        "specific peace proposal. Reject old cabinets, unrelated meetings, historic groups, crowds or "
                        "unidentified people which viewers could take as the currently described people or event. "
                        "Check identity as carefully as location. Choose real photographs of named public buildings, places, public figures "
                        "in their official capacity or clearly relevant objects. Exclude scans of text, staged or "
                        "generated scenes, artwork, labels, unrelated lookalikes, minors, private individuals, "
                        "graphic or operational scenes. Every subject field must copy a short contiguous phrase "
                        "verbatim from the specific file's TITLE, 2–55 characters (exclude filename extension). "
                        "Choose a recognizable name or place. No added or translated words. A description can refer "
                        "to people who are cropped out of this specific version; name only the person/place actually "
                        "identified in the file TITLE. Do not identify participants just because they attended the event. "
                        "Never present a file photo as showing the current event, action, result or allegation. "
                        "When a previous visual review is supplied, replace mismatched pictures or correct captions "
                        "specifically identified there. Prefer an equally relevant photo from the edition archive. If there are insufficient "
                        "relevant images, set suitable false and return no shots.", {**story, "options":options}, SELECTION)
        shots = choice.get("shots") or []
        if choice.get("suitable") is not True or len(shots) != len(story["beats"]):
            break
        ids = [shot.get("photo_id") for shot in shots]
        if not 2 <= len(set(ids)) <= 7 or any(i not in available for i in ids):
            raise PhotoHold("Photo selection lacks verified source IDs or visual variety")
        for shot in shots:
            item = available[shot["photo_id"]]
            shot["subject"] = grounded_caption(shot.get("subject"), item["title"])
        rejected = []
        for key in dict.fromkeys(ids):
            if key not in cached:
                try:
                    cached[key] = write_jpeg(available[key], folder)
                except URLError:
                    download_failed = True
                    rejected.append(key)
                except (ValueError, OSError, Image.DecompressionBombError):
                    rejected.append(key)
        if rejected:
            for key in rejected:
                del available[key]
            continue
        if len({cached[k]["sha256"] for k in ids}) != len(set(ids)):
            raise PhotoHold("Different source credits returned identical photo bytes")
        photos = [{**cached[s["photo_id"]], "label":"File photo · "+text(s["subject"])} for s in shots]
        temp = folder/"credits.json.tmp"
        temp.write_text(json.dumps(photos, ensure_ascii=False, indent=2)+"\n", encoding="utf-8")
        temp.replace(folder/"credits.json")
        return photos
    if download_failed:
        raise OSError("Public photo download unavailable; retry the selected edition")
    raise PhotoHold("No complete set of relevant, licensed illustrations passed selection")
