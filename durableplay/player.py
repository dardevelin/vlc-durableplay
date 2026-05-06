"""Player factory.

mpv is the default and only required runtime player.
libVLC is kept as an optional backend for users who explicitly opt in
via `--force-load-vlc` (handled in cli.py) or `prefer="libvlc"`.

`Player(...)` returns whichever implementation was chosen. Both
implementations share the same public surface, so callers (sync.py,
cli.py) don't care which they got.
"""

from __future__ import annotations

import asyncio
import shutil
from pathlib import Path


async def sleep_until_local(target_local_ms: int, now_fn) -> None:
    """Sleep our asyncio loop until `target_local_ms` (in our local clock)."""
    delta = (target_local_ms - now_fn()) / 1000.0
    if delta > 0:
        await asyncio.sleep(delta)


def have_mpv() -> bool:
    return shutil.which("mpv") is not None


def Player(
    path: Path,
    loop: asyncio.AbstractEventLoop | None = None,
    backend=None,
    prefer: str | None = None,
):
    """Construct an MpvPlayer (default) or a LibVLCPlayer.

    `prefer` may be "mpv", "libvlc", or None. None auto-picks mpv when
    it's on $PATH. The libVLC import only happens when libvlc is asked
    for explicitly — keeps the python-vlc/PyObjC dependencies optional.
    """
    if prefer == "libvlc":
        from .player_libvlc import LibVLCPlayer
        return LibVLCPlayer(path, loop=loop, backend=backend)
    # Default path: mpv. If the user didn't ask for libvlc, mpv is required.
    if not have_mpv() and prefer != "mpv":
        raise RuntimeError(
            "mpv is required but not found on $PATH.\n"
            "  install: brew install mpv  (or apt/scoop/winget)\n"
            "  alternative: re-run with --force-load-vlc to use the libVLC backend "
            "(requires `pip install durableplay[vlc]`)"
        )
    from .player_mpv import MpvPlayer
    return MpvPlayer(path, loop=loop)
