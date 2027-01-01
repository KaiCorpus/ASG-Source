"""Check the archives' exact source paths and bytes without executing source code."""
import ast
import hashlib
import json
from pathlib import Path
import re
import sys

EXPECTED = frozenset({
    "source/edition_cadence.py",
    "source/news_auto_queue.py",
    "source/newsroom.py",
    "source/server_authorize.py",
    "source/server_newsroom.py",
    "source/server_photos.py",
    "source/server_playlist.py",
    "source/server_presentation.py",
    "source/server_produce.py",
    "source/server_publish.py",
    "source/server_render.py",
    "source/server_voice.py",
    "source/server_worker.py",
})


def require(condition, message):
    if not condition:
        raise ValueError(message)


def verify(root):
    source = root / "source"
    manifest = root / "SOURCE_MANIFEST.json"
    require(source.is_dir() and not source.is_symlink() and source.resolve() == source,
            "Source directory must be the original, non-linked directory.")
    require(manifest.is_file() and not manifest.is_symlink() and manifest.resolve() == manifest,
            "Manifest must be the original, non-linked file.")
    data = json.loads(manifest.read_text(encoding="utf-8"))
    require(isinstance(data, dict) and type(data.get("format")) is int and data["format"] == 1,
            "Unsupported manifest format.")
    rows = data.get("files")
    require(isinstance(rows, list) and len(rows) == len(EXPECTED), "Unexpected manifest member count.")
    actual = {"source/" + entry.name for entry in source.iterdir()}
    require(actual == EXPECTED, "Source directory has unexpected or missing members.")
    seen = set()
    for row in rows:
        require(isinstance(row, dict), "Invalid manifest entry.")
        name = row.get("file")
        require(isinstance(name, str) and name in EXPECTED and name not in seen,
                "Unknown or duplicate source manifest member.")
        size, digest = row.get("bytes"), row.get("sha256")
        require(type(size) is int and size >= 0 and isinstance(digest, str)
                and re.fullmatch("[0-9a-f]{64}", digest), "Invalid source size or digest.")
        path = root / name
        require(path.parent == source and not path.is_symlink() and path.is_file()
                and path.resolve() == path, "Source member is not a regular, non-linked file.")
        raw = path.read_bytes()
        require(len(raw) == size and hashlib.sha256(raw).hexdigest() == digest,
                "Source member differs from its declared exact bytes: " + name)
        ast.parse(raw, filename=name)
        seen.add(name)
    require(seen == EXPECTED, "Manifest does not enumerate every source member.")


if __name__ == "__main__":
    try:
        verify(Path(__file__).resolve().parent)
    except (OSError, ValueError, SyntaxError, TypeError) as exc:
        print(f"Source verification failed: {exc}", file=sys.stderr)
        raise SystemExit(1)
    print("Verified 13 archived source files; syntax and SHA256 match. Nothing executed.")

