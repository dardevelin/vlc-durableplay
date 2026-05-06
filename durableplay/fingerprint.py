"""Sampled content fingerprint.

Hashes file size + three 64KB samples (start, middle, end). Sub-second
even on multi-GB files; collisions between distinct media files are
astronomically unlikely. This is what lets a joiner point at a folder
and find the right file the host is playing.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

from .crypto import salted_fingerprint

SAMPLE_SIZE = 64 * 1024


def fingerprint_file(path: Path) -> str:
    """Return hex digest covering size + start/middle/end 64KB chunks."""
    size = path.stat().st_size
    h = hashlib.sha256()
    h.update(size.to_bytes(8, "big"))
    with path.open("rb") as f:
        h.update(f.read(SAMPLE_SIZE))
        if size > SAMPLE_SIZE * 2:
            f.seek(max(0, size // 2 - SAMPLE_SIZE // 2))
            h.update(f.read(SAMPLE_SIZE))
        if size > SAMPLE_SIZE:
            f.seek(max(0, size - SAMPLE_SIZE))
            h.update(f.read(SAMPLE_SIZE))
    return h.hexdigest()


MEDIA_EXTS = {
    ".mkv", ".mp4", ".avi", ".mov", ".m4v", ".webm", ".flv", ".wmv",
    ".mp3", ".m4a", ".flac", ".ogg", ".wav", ".opus",
}


def find_match_salted(target: Path, salted_fp: str, room_key: bytes) -> Path | None:
    """Find a local file whose salted fingerprint matches `salted_fp`.

    Each candidate's raw fingerprint is HMAC'd with the room key in-process,
    then compared. The raw fingerprint never leaves the machine.
    """
    if target.is_file():
        candidates = [target]
    else:
        candidates = [
            p for p in target.rglob("*")
            if p.is_file() and p.suffix.lower() in MEDIA_EXTS
        ]
    for p in candidates:
        if salted_fingerprint(fingerprint_file(p), room_key) == salted_fp:
            return p
    return None


def pick_default_track(target: Path) -> Path:
    """Pick the file a host opens by default when given a folder."""
    if target.is_file():
        return target
    candidates = sorted(
        p for p in target.rglob("*")
        if p.is_file() and p.suffix.lower() in MEDIA_EXTS
    )
    if not candidates:
        raise FileNotFoundError(f"no media files under {target}")
    return candidates[0]
