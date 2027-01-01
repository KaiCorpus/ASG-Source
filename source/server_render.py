"""Render a photo-led English news edition with measured narration and captions."""
from __future__ import annotations

from array import array
from datetime import date
from functools import lru_cache
import hashlib
import io
import json
import math
import os
from pathlib import Path
import subprocess
import tempfile
from urllib.parse import urlsplit
import wave

from PIL import Image, ImageChops, ImageDraw, ImageEnhance, ImageFilter, ImageFont, ImageOps, ImageStat, UnidentifiedImageError

from server_presentation import RENDERER_PROFILE, edition_digest


INK, WHITE, PURPLE, AMBER, MUTED = "#09090D", "#F5F4F7", "#A78BDA", "#E2B260", "#A39EAF"
FFMPEG = ["ffmpeg", "-nostdin", "-hide_banner", "-filter_threads", "1", "-threads", "2"]


class MediaHold(ValueError):
    """A specific edition failed a presentation or technical QC gate."""


@lru_cache(maxsize=32)
def font(size, face="regular"):
    names = {"regular": ("DejaVuSans.ttf", "arial.ttf"), "mono": ("DejaVuSansMono.ttf", "consola.ttf"),
             "bold": ("DejaVuSans-Bold.ttf", "arialbd.ttf")}
    filename, windows = names[face]
    path = Path(os.environ.get("ATH_FONT_DIR", "/usr/share/fonts/truetype/dejavu")) / filename
    return ImageFont.truetype(str(path if path.exists() else windows if os.name == "nt" else filename), size)


def wrap(text, face, width, break_word=False):
    lines = []
    for word in text.split():
        if face.getlength(word) > width:
            if not break_word:
                return None
            fragment = ""
            for letter in word:
                if fragment and face.getlength(fragment + letter) > width:
                    lines.append(fragment)
                    fragment = ""
                fragment += letter
            lines.append(fragment)
            continue
        if lines and face.getlength(lines[-1] + " " + word) <= width:
            lines[-1] += " " + word
        else:
            lines.append(word)
    return lines


def text_block(draw, xy, width, height, text, face, sizes, color):
    """Try smaller sizes before breaking a long name across two display lines."""
    sizes = tuple(sizes)
    for size in sizes:
        style = font(size, face)
        lines = wrap(text, style, width, break_word=size == sizes[-1])
        leading = math.ceil(size * 1.24)
        if lines is not None and leading * len(lines) <= height:
            break
    else:
        raise MediaHold(f"Text exceeds the {face} layout area")
    x, y = xy
    for line in lines:
        draw.text((x, y), line, fill=color, font=style, anchor="lt")
        y += leading


PHOTO_SIZE = (1080, 1136)


def compose_photo(source):
    # Preserve wide panoramas and tall portraits. For similar aspect ratios,
    # a light crop avoids borders without removing most of the original frame.
    ratio = (source.width / source.height) / (PHOTO_SIZE[0] / PHOTO_SIZE[1])
    if min(ratio, 1 / ratio) >= .73:
        return ImageOps.fit(source, PHOTO_SIZE, Image.Resampling.LANCZOS, centering=(.5, .43))
    small = ImageOps.fit(source, (108, 114), Image.Resampling.BILINEAR).filter(ImageFilter.GaussianBlur(5))
    backdrop = ImageEnhance.Brightness(small).enhance(.48).resize(PHOTO_SIZE, Image.Resampling.BICUBIC)
    main = ImageOps.contain(source, PHOTO_SIZE, Image.Resampling.LANCZOS)
    backdrop.paste(main, ((PHOTO_SIZE[0] - main.width) // 2, (PHOTO_SIZE[1] - main.height) // 2))
    return backdrop


def verified_photos(job, edition):
    photos = edition.get("photos")
    if not isinstance(photos, list) or len(photos) != len(edition["beats"]):
        raise MediaHold("Every beat needs a credited story photo")
    root = job.resolve()
    images, checked_files = {}, {}
    for p in photos:
        required = ("file", "sha256", "title", "author", "license", "source_url", "license_url", "label", "changes")
        if not isinstance(p, dict) or any(not isinstance(p.get(k), str) or not p[k].strip() for k in required):
            raise MediaHold("Story photo is missing its source or attribution")
        for field in ("source_url", "license_url"):
            link = urlsplit(p[field])
            if link.scheme != "https" or not link.hostname or link.username or link.password:
                raise MediaHold("Story photo needs HTTPS source and license links")
        name = Path(p["file"])
        path = (root / name).resolve()
        if name.is_absolute() or ".." in name.parts or not path.is_relative_to(root) or not path.is_file():
            raise MediaHold("Story photo must be a regular job-local file")
        digest = p["sha256"]
        if path in checked_files:
            if checked_files[path] != digest:
                raise MediaHold("Story photo digest mismatch")
            continue
        if not 0 < path.stat().st_size <= 24 * 1024 * 1024:
            raise MediaHold("Story photo exceeds the supported file size")
        data = path.read_bytes()
        if hashlib.sha256(data).hexdigest() != digest:
            raise MediaHold("Story photo digest mismatch")
        checked_files[path] = digest
        if digest in images:
            continue
        try:
            with Image.open(io.BytesIO(data), formats=("JPEG", "PNG", "WEBP")) as photo:
                if (photo.width * photo.height > 36000000 or min(photo.size) < 240
                        or max(photo.size) < 480 or getattr(photo, "is_animated", False)):
                    raise MediaHold("Story photo dimensions or frame count are unsuitable")
                source = ImageOps.exif_transpose(photo).convert("RGB")
                if max(ImageStat.Stat(source.resize((32, 32))).stddev) < 3:
                    raise MediaHold("Story photo is visually blank")
                images[digest] = compose_photo(source)
        except (UnidentifiedImageError, Image.DecompressionBombError, OSError) as exc:
            raise MediaHold("Story photo is not a valid static raster image") from exc
    if len(images) < 2:
        raise MediaHold("At least two distinct story photos are required")
    review = edition.get("photo_review", {})
    if (not isinstance(review, dict) or review.get("approved") is not True
            or review.get("photo_sha256_by_beat") != [p["sha256"] for p in photos]):
        raise MediaHold("Photo review did not approve this sequence of images")
    return images


def scene(edition, index, photo, date_label, sources):
    info = edition["photos"][index]
    image = Image.new("RGB", (1080, 1920), INK)
    image.paste(photo, (0, 0))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((60, 105, 550, 179), radius=8, fill=INK, outline=PURPLE, width=3)
    draw.text((83, 123), "ASG NEWS BRIEF", fill=WHITE, font=font(38, "bold"), anchor="lt")
    draw.rounded_rectangle((60, 194, 390, 244), radius=5, fill=INK)
    draw.text((79, 205), date_label, fill=AMBER, font=font(28, "mono"), anchor="lt")
    label = info["label"].strip()
    if not label.lower().startswith(("file photo", "context photo", "archive photo", "illustrative photo")):
        label = "File photo · " + label
    text_block(draw, (62, 1150), 910, 65, label, "bold", (29, 26, 23), WHITE)
    credit = f'{info["author"]}  ·  {info["license"]}'
    text_block(draw, (62, 1216), 900, 85, credit, "regular", (28, 25, 22, 19), MUTED)
    heading = edition["beats"][index]["heading"]
    text_block(draw, (62, 1310), 860, 169, heading, "bold", (70, 60, 52, 44, 37), WHITE)
    draw.rectangle((62, 1484, 184, 1491), fill=PURPLE)
    source_line = "Reporting · " + " / ".join(dict.fromkeys(sources))
    text_block(draw, (62, 1686), 850, 89, source_line, "regular", (27, 24, 21, 18), MUTED)
    step = 848 / len(edition["beats"])
    for pos in range(len(edition["beats"])):
        x = 62 + step * pos
        draw.rectangle((round(x), 1788, round(x + step - 5), 1793), fill=AMBER if pos <= index else "#46414F")
    return image


def captioned(scene_image, caption):
    frame = scene_image.copy()
    text_block(ImageDraw.Draw(frame), (62, 1516), 855, 156, caption, "bold", (48, 43, 38, 33), WHITE)
    return frame


def run(args, cwd=None, stdin=None, timeout=300):
    return subprocess.run(args, cwd=cwd, input=stdin, text=True, encoding="utf-8",
                          errors="replace", capture_output=True, check=True, timeout=timeout)


def narration(work, beats):
    from server_voice import matches_profile, synthesize_batch

    paths = [work / f"speech-{i}.wav" for i in range(len(beats))]
    profile = synthesize_batch([b["narration"] for b in beats], paths)
    if not matches_profile(profile):
        raise MediaHold("Narration did not use the approved voice reference and model")
    rate, position, times = None, 0, []
    with wave.open(str(work / "voice.wav"), "wb") as out:
        for src in paths:
            with wave.open(str(src), "rb") as clip:
                if (clip.getnchannels() != 1 or clip.getsampwidth() != 2
                        or clip.getframerate() != 24000 or clip.getcomptype() != "NONE"):
                    raise MediaHold("Inconsistent PCM from narration model")
                if rate is None:
                    rate = clip.getframerate()
                    out.setparams((1, 2, rate, 0, "NONE", "not compressed"))
                pcm = array("h", clip.readframes(clip.getnframes()))
            # Keep consonant onsets and a short natural pause between beats.
            first = next((i for i, sample in enumerate(pcm) if abs(sample) > 125), None)
            if first is None:
                raise MediaHold("Silent narration beat")
            last = len(pcm) - next(i for i, sample in enumerate(reversed(pcm)) if abs(sample) > 125)
            samples = pcm[max(0, first - int(rate * .055)): min(len(pcm), last + int(rate * .08))]
            samples.extend(array("h", [0]) * int(rate * .16))
            out.writeframesraw(samples.tobytes())
            times.append((position / rate, (position + len(samples)) / rate))
            position += len(samples)
    return times, profile


def subtitle_time(seconds):
    milliseconds = round(seconds * 1000)
    minutes, remainder = divmod(milliseconds, 60000)
    s, ms = divmod(remainder, 1000)
    return f"00:{minutes:02}:{s:02},{ms:03}"


def loudness(path):
    cmd = [*FFMPEG, "-i", str(path), "-vn", "-af",
           "aformat=channel_layouts=stereo,loudnorm=I=-16:TP=-2.3:LRA=7:print_format=json", "-f", "null", "-"]
    log = run(cmd).stderr
    values = json.loads(log[log.rindex("{"):log.rindex("}") + 1])
    if not all(math.isfinite(float(values[key])) for key in ("input_i", "input_tp", "input_lra", "input_thresh", "target_offset")):
        raise MediaHold("Invalid audio loudness")
    return values


def media_qc(path, duration):
    details = json.loads(run(["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)]).stdout)
    video, audio = details["streams"]
    if (video["codec_name"], video["width"], video["height"], video["avg_frame_rate"], video["pix_fmt"]) != (
            "h264", 1080, 1920, "30/1", "yuv420p"):
        raise MediaHold("Video format failed QC")
    if (audio["codec_name"], audio["channels"], audio["sample_rate"]) != ("aac", 2, "48000"):
        raise MediaHold("Audio format failed QC")
    if any(abs(float(stream["duration"]) - duration) > .08 for stream in (video, audio)):
        raise MediaHold("Audio/video duration mismatch")
    run([*FFMPEG, "-v", "error", "-xerror", "-i", str(path), "-map", "0", "-f", "null", "-"])
    final = loudness(path)
    if abs(float(final["input_i"]) + 16) > 1 or float(final["input_tp"]) > -1.5:
        raise MediaHold("Master loudness failed QC")
    return {"duration_seconds": round(duration, 3), "integrated_lufs": float(final["input_i"]),
            "peak_dbtp": float(final["input_tp"]), "full_decode": True, "width": 1080, "height": 1920,
            "fps": 30, "audio_rate": 48000, "captions": "English burned-in and SRT"}


def check_encoded_photos(path, samples):
    """Compare an actual encoded frame per beat to that beat's credited photo."""
    size = (216, 384)
    selector = "+".join(f"eq(n,{number})" for number, _ in samples)
    data = subprocess.run(
        [*FFMPEG, "-v", "error", "-xerror", "-i", str(path), "-an", "-vf",
         f"select='{selector}',scale=216:384:flags=area", "-fps_mode", "passthrough",
         "-pix_fmt", "rgb24", "-f", "rawvideo", "-"], capture_output=True, check=True, timeout=300,
    ).stdout
    frame_bytes = size[0] * size[1] * 3
    if len(data) != len(samples) * frame_bytes:
        raise MediaHold("Encoded master is missing an expected photo beat")
    for i, (_, expected) in enumerate(samples):
        actual = Image.frombytes("RGB", size, data[i * frame_bytes:(i + 1) * frame_bytes])
        # Exclude the overlaid masthead and dynamic subtitles. In the separate
        # credit region, evaluate the glyph pixels instead of the dark panel.
        diff = ImageChops.difference(expected, actual)
        photo_error = ImageStat.Stat(diff.crop((0, 51, 216, 225))).mean
        credit_region = (10, 243, 197, 261)
        credit_mask = expected.crop(credit_region).convert("L").point(lambda value: 255 if value > 62 else 0)
        if not credit_mask.getbbox():
            raise MediaHold("Expected photo credit is blank")
        credit_error = ImageStat.Stat(diff.crop(credit_region), credit_mask).mean
        if max(photo_error) > 12 or max(credit_error) > 35:
            raise MediaHold("Encoded master does not match the credited story photo")


def render(job, edition, history):
    beats = edition["beats"]
    images = verified_photos(job, edition)
    source_by_id = {source["id"]: source for source in edition["sources"]}
    date_label = max(date.fromisoformat(row["published_at"][:10]) for row in edition["sources"]).strftime("%d %b %Y").upper()
    with tempfile.TemporaryDirectory(dir=job, prefix="render-") as tmp:
        work = Path(tmp)
        times, voice_profile = narration(work, beats)
        raw_duration = times[-1][1]
        lower, upper = (75, 95) if history else (60, 80)
        # Small tempo adjustments avoid either silence padding or unnaturally fast speech.
        target = max(lower + .2, min(upper - .2, raw_duration))
        tempo = raw_duration / target
        if not .84 <= tempo <= 1.18:
            raise MediaHold("Narration duration is outside the edition profile")
        scaled = [(start / tempo, end / tempo) for start, end in times]
        run([*FFMPEG, "-v", "error", "-i", str(work / "voice.wav"), "-af", f"atempo={tempo:.7f}",
             "-ac", "2", "-ar", "48000", str(work / "timed.wav")])
        with wave.open(str(work / "timed.wav"), "rb") as timed:
            actual = timed.getnframes() / timed.getframerate()
        if not lower <= actual <= upper or abs(actual - target) > .1:
            raise MediaHold("Timed audio is outside the edition profile")
        scaled[-1] = (scaled[-1][0], actual)
        concat, subtitles, samples = ["ffconcat version 1.0"], [], []
        previous_frame, number = 0, 0
        for index, ((start, end), beat) in enumerate(zip(scaled, beats)):
            # Short phrases stay visible in the same scene. Anchor each scene's
            # caption timing to its actual recorded WAV boundaries.
            words = beat["narration"].split()
            count = max(1, math.ceil(len(words) / 7))
            groups = [" ".join(words[round(i*len(words)/count):round((i+1)*len(words)/count)]) for i in range(count)]
            letters, offset = sum(map(len, groups)), 0
            sources = [source_by_id[ref["source"]]["outlet"] for ref in beat["support"]]
            if index == len(beats) - 1:
                sources = [row["outlet"] for row in edition["sources"]]
            background = scene(edition, index, images[edition["photos"][index]["sha256"]], date_label, sources)
            first_frame = previous_frame
            for phrase in groups:
                offset += len(phrase)
                endpoint = round(30 * (start + (end - start) * offset / letters))
                if endpoint <= previous_frame:
                    raise MediaHold("Invalid caption timing")
                frame = captioned(background, phrase)
                name = f"frame-{number:03d}.png"
                frame.save(work / name, compress_level=1)
                if number == 0:
                    background.save(job / "cover.jpg", quality=85)
                concat.extend([f"file '{name}'", "option framerate 30", f"duration {(endpoint-previous_frame)/30:.7f}"])
                number += 1
                subtitles.append(f"{number}\n{subtitle_time(previous_frame/30)} --> {subtitle_time(endpoint/30)}\n{phrase}\n")
                previous_frame = endpoint
            samples.append(((first_frame + previous_frame) // 2, background.resize((216, 384), Image.Resampling.BOX)))
        concat.extend([f"file '{name}'", "option framerate 30"])
        (work / "frames.txt").write_text("\n".join(concat) + "\n", encoding="ascii")
        (job / "captions.srt").write_text("\n".join(subtitles), encoding="utf-8")
        first = loudness(work / "timed.wav")
        norm = ("loudnorm=I=-16:TP=-2.3:LRA=7:linear=true:"
                f"measured_I={first['input_i']}:measured_TP={first['input_tp']}:measured_LRA={first['input_lra']}:"
                f"measured_thresh={first['input_thresh']}:offset={first['target_offset']}")
        run([*FFMPEG, "-v", "error", "-f", "concat", "-safe", "0", "-i", "frames.txt", "-i", "timed.wav",
             "-vf", "fps=30,setsar=1,format=yuv420p", "-af", norm, "-t", f"{previous_frame/30:.7f}",
             "-c:v", "libx264", "-tune", "stillimage", "-preset", "veryfast", "-threads:v", "2",
             "-crf", "19", "-c:a", "aac", "-ar", "48000", "-ac", "2", "-b:a", "160k", "-movflags", "+faststart",
             "master.mp4"], cwd=work, timeout=600)
        qc = media_qc(work / "master.mp4", actual)
        check_encoded_photos(work / "master.mp4", samples)
        (work / "master.mp4").replace(job / "final.mp4")
        return {**qc, "renderer_profile": RENDERER_PROFILE, "edition_sha256": edition_digest(edition),
                "photo_count": len(images), "photo_sha256_by_beat": [p["sha256"] for p in edition["photos"]],
                "photo_credits_visible": True, "verified_photo_frames": len(samples), "voice_profile": voice_profile}
