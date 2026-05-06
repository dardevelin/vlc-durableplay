"""libVLC-backed Player. Lazy-loaded — never imported unless the user
explicitly opts in via `--force-load-vlc` (or `prefer="libvlc"`).

Hides libVLC's threading model: event callbacks fire on libVLC threads
(libVLC is NOT reentrant — don't call libvlc from inside the callback).
We bridge to the asyncio loop with `call_soon_threadsafe` and surface
user-driven UI events (pause/play/seek) as asyncio events the sync
engine can react to.

To avoid infinite loops when the sync engine itself calls play/pause/
set_time, every libvlc-issued command opens a short suppression window
during which incoming VLC events are ignored.

Optional dependency: install with `pip install durableplay[vlc]`.
"""

from __future__ import annotations

import asyncio
import logging
import time
from contextlib import contextmanager
from pathlib import Path

try:
    import vlc
except ImportError as e:
    raise ImportError(
        "python-vlc is not installed. Install it with: "
        "pip install durableplay[vlc]\n"
        "Or use the default mpv backend (recommended): brew install mpv"
    ) from e

log = logging.getLogger(__name__)

SUPPRESS_WINDOW_S = 0.6
USER_SEEK_THRESHOLD_MS = 1500


class UserEvent:
    PAUSE = "pause"
    PLAY = "play"
    SEEK = "seek"


class LibVLCPlayer:
    def __init__(
        self,
        path: Path,
        loop: asyncio.AbstractEventLoop | None = None,
        backend=None,
    ):
        if not path.exists():
            raise FileNotFoundError(path)
        self._instance = vlc.Instance("--no-video-title-show")
        self._player = self._instance.media_player_new()
        media = self._instance.media_new(str(path))
        self._player.set_media(media)
        if backend is not None:
            backend.attach_to_player(self._player)
        self._player.play()
        self._player.set_pause(1)

        self._loop = loop or asyncio.get_event_loop()
        self._suppress_until = 0.0
        self._expected_position_fn = None
        self._user_events: asyncio.Queue[tuple[str, int]] = asyncio.Queue()
        self._attach_events()

    def play(self) -> None:
        self._suppress()
        self._player.set_pause(0)

    def pause(self) -> None:
        self._suppress()
        self._player.set_pause(1)

    def set_time(self, ms: int) -> None:
        self._suppress()
        self._player.set_time(max(0, int(ms)))

    def get_time(self) -> int:
        t = self._player.get_time()
        return max(0, int(t))

    def is_paused(self) -> bool:
        return self._player.get_state() != vlc.State.Playing

    def get_length(self) -> int:
        return max(0, int(self._player.get_length()))

    def set_video_fit(self) -> None:
        try:
            self._player.video_set_crop_geometry(None)
            self._player.video_set_aspect_ratio(None)
            self._player.video_set_scale(0.0)
        except Exception:
            pass

    def set_video_fill(self, win_w: int, win_h: int) -> None:
        try:
            if win_w > 0 and win_h > 0:
                self._player.video_set_crop_geometry(f"{int(win_w)}:{int(win_h)}")
            self._player.video_set_aspect_ratio(None)
            self._player.video_set_scale(0.0)
        except Exception:
            pass

    def set_expected_position_fn(self, fn) -> None:
        self._expected_position_fn = fn

    @property
    def user_events(self) -> "asyncio.Queue[tuple[str, int]]":
        return self._user_events

    def release(self) -> None:
        try:
            self._detach_events()
        except Exception:
            pass
        try:
            self._player.stop()
        except Exception:
            pass

    def _suppress(self) -> None:
        self._suppress_until = time.monotonic() + SUPPRESS_WINDOW_S

    @contextmanager
    def _suppression(self):
        self._suppress()
        try:
            yield
        finally:
            pass

    def _is_suppressed(self) -> bool:
        return time.monotonic() < self._suppress_until

    def _attach_events(self) -> None:
        em = self._player.event_manager()
        em.event_attach(vlc.EventType.MediaPlayerPaused, self._on_paused)
        em.event_attach(vlc.EventType.MediaPlayerPlaying, self._on_playing)
        em.event_attach(vlc.EventType.MediaPlayerTimeChanged, self._on_time)

    def _detach_events(self) -> None:
        em = self._player.event_manager()
        em.event_detach(vlc.EventType.MediaPlayerPaused)
        em.event_detach(vlc.EventType.MediaPlayerPlaying)
        em.event_detach(vlc.EventType.MediaPlayerTimeChanged)

    def _on_paused(self, _event) -> None:
        if self._is_suppressed():
            return
        try:
            pos = self.get_time()
        except Exception:
            pos = 0
        self._loop.call_soon_threadsafe(
            self._user_events.put_nowait, (UserEvent.PAUSE, pos)
        )

    def _on_playing(self, _event) -> None:
        if self._is_suppressed():
            return
        try:
            pos = self.get_time()
        except Exception:
            pos = 0
        self._loop.call_soon_threadsafe(
            self._user_events.put_nowait, (UserEvent.PLAY, pos)
        )

    def _on_time(self, _event) -> None:
        if self._is_suppressed():
            return
        if self._expected_position_fn is None:
            return
        try:
            new_time = int(self._player.get_time())
            expected = int(self._expected_position_fn())
        except Exception:
            return
        if abs(new_time - expected) > USER_SEEK_THRESHOLD_MS:
            self._loop.call_soon_threadsafe(
                self._user_events.put_nowait, (UserEvent.SEEK, new_time)
            )
