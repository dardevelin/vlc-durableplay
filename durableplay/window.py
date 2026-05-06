"""Cross-platform native video window backends.

macOS: AppKit needs a "regular" activation policy and an NSWindow/NSView
       whose pointer we hand to libVLC via `set_nsobject`. AppKit's main
       loop must run on the process main thread, so the asyncio loop
       runs on a background thread (see `cli.run_with_window`).

Linux: libVLC's xcb_x11 / xcb_xv vout creates its own X window when no
       parent is supplied. No work needed beyond constructing the player.

Windows: libVLC's directx vout creates its own HWND. Same as Linux.
"""

from __future__ import annotations

import asyncio
import signal
import sys
import threading


IS_MAC = sys.platform == "darwin"
IS_WIN = sys.platform.startswith("win")
IS_LINUX = sys.platform.startswith("linux")


# Keyboard codes — symbolic so callers don't depend on platform constants.
KEY_SPACE = "space"
KEY_LEFT = "left"
KEY_RIGHT = "right"
KEY_REWIND = "rewind"
KEY_FIT = "fit"
KEY_QUIT = "quit"


class WindowBackend:
    """Base interface. `prepare()` returns an opaque handle suitable for
    `media_player.set_nsobject` / `set_xwindow` / `set_hwnd`, or None if
    libVLC should self-host its own window.

    Backends also surface keyboard input via `key_events`, an asyncio queue
    fed strings like "space", "left", "right", "quit". Backends are
    responsible for installing their own signal handlers so Ctrl+C works.
    """

    def __init__(self):
        self._key_events: asyncio.Queue[str] | None = None
        self._asyncio_loop: asyncio.AbstractEventLoop | None = None
        self._shutdown_event: asyncio.Event | None = None
        self._player = None

    def set_shutdown_event(self, event: asyncio.Event) -> None:
        """Runner sets this so the backend can request a graceful shutdown
        (e.g. on SIGINT) instead of just yanking the GUI loop out from under it."""
        self._shutdown_event = event

    def set_player(self, player) -> None:
        """Hand the Player to the backend so the chrome (slider, time label,
        play/pause button) can read its state on the GUI thread."""
        self._player = player

    def prepare(self) -> int | None:
        return None

    def attach_to_player(self, player) -> None:
        """Default: tell libVLC to manage its own window. Overridden on macOS."""
        return

    def get_key_events(self) -> asyncio.Queue[str]:
        if self._key_events is None:
            self._key_events = asyncio.Queue()
        return self._key_events

    def run_main_loop(self, asyncio_main, *args) -> None:
        """Run the GUI mainloop on the main thread, with asyncio on a worker.

        Default (Linux/Windows): no GUI mainloop required — run asyncio
        directly on the main thread. SIGINT works naturally.
        """
        asyncio.run(asyncio_main(*args))

    def schedule_quit(self) -> None:
        """Ask the GUI mainloop to terminate cleanly."""
        return


# ---------------------------------------------------------------------------
# Linux / Windows: nothing to do
# ---------------------------------------------------------------------------


class DefaultBackend(WindowBackend):
    pass


# ---------------------------------------------------------------------------
# macOS
# ---------------------------------------------------------------------------


class MacBackend(WindowBackend):
    """Open an NSWindow + NSView, register us as a regular app, hand the
    view pointer to libVLC. Captures keystrokes via a custom NSView subclass.

    Lifecycle:
      main thread:        NSApp.run()       (AppKit run loop)
      background thread:  asyncio.run(...)  (sync engine + Nostr)

    The window/view is created on the main thread before NSApp.run() starts;
    libVLC will call into Cocoa from its own threads, but we only ever touch
    AppKit objects from the main thread (via performSelectorOnMainThread).
    """

    def __init__(self, title: str = "durableplay"):
        super().__init__()
        self.title = title
        self._window = None
        self._view = None
        self._app = None
        self._view_id: int | None = None
        self._ready = threading.Event()

    def prepare(self) -> int | None:
        import objc
        from AppKit import (
            NSApplication,
            NSApplicationActivationPolicyRegular,
            NSBackingStoreBuffered,
            NSColor,
            NSWindow,
            NSWindowStyleMaskTitled,
            NSWindowStyleMaskResizable,
            NSWindowStyleMaskClosable,
            NSView,
        )
        from Foundation import NSMakeRect

        if self._view_id is not None:
            return self._view_id

        app = NSApplication.sharedApplication()
        app.setActivationPolicy_(NSApplicationActivationPolicyRegular)
        DurableplayDelegate = _make_app_delegate(self)
        self._delegate = DurableplayDelegate.alloc().init()
        app.setDelegate_(self._delegate)
        self._app = app

        rect = NSMakeRect(200.0, 200.0, 960.0, 540.0)
        style = (
            NSWindowStyleMaskTitled
            | NSWindowStyleMaskResizable
            | NSWindowStyleMaskClosable
        )
        win = NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
            rect, style, NSBackingStoreBuffered, False
        )
        win.setTitle_(self.title)
        win.setReleasedWhenClosed_(False)
        win.setBackgroundColor_(NSColor.blackColor())

        # Container view. Video subview fills the top region; toolbar pinned
        # to the bottom 44px. NSAutoresizingMaskOptions handle resize.
        from AppKit import (
            NSViewWidthSizable,
            NSViewHeightSizable,
            NSViewMinYMargin,
            NSViewMaxYMargin,
        )

        TOOLBAR_HEIGHT = 44.0
        win_w, win_h = 960.0, 540.0

        VLCKeyView = _make_key_view_class(self)
        container = VLCKeyView.alloc().initWithFrame_(NSMakeRect(0, 0, win_w, win_h))
        container.setAutoresizingMask_(NSViewWidthSizable | NSViewHeightSizable)

        # Video view (no key handling — keys are caught by container).
        video_view = NSView.alloc().initWithFrame_(
            NSMakeRect(0, TOOLBAR_HEIGHT, win_w, win_h - TOOLBAR_HEIGHT)
        )
        video_view.setAutoresizingMask_(NSViewWidthSizable | NSViewHeightSizable)
        container.addSubview_(video_view)

        # Toolbar bar at the bottom.
        toolbar = _build_toolbar(self, win_w, TOOLBAR_HEIGHT)
        toolbar.setAutoresizingMask_(NSViewWidthSizable | NSViewMaxYMargin)
        container.addSubview_(toolbar)

        win.setContentView_(container)
        win.makeFirstResponder_(container)
        win.makeKeyAndOrderFront_(None)
        app.activateIgnoringOtherApps_(True)

        self._window = win
        self._view = video_view
        self._container = container
        self._toolbar = toolbar
        # libVLC's set_nsobject accepts the integer value of the NSView's
        # underlying Objective-C pointer. PyObjC exposes it via pyobjc_id().
        self._view_id = objc.pyobjc_id(video_view)
        self._ready.set()
        return self._view_id

    def attach_to_player(self, player) -> None:
        # `player` is the inner libvlc.MediaPlayer (Player._player).
        # The window must already be prepared on the main thread.
        if self._view_id is None:
            raise RuntimeError(
                "MacBackend.prepare() must be called on the main thread "
                "before attach_to_player()"
            )
        player.set_nsobject(self._view_id)

    def run_main_loop(self, asyncio_main, *args) -> None:
        """AppKit on the main thread, asyncio on a background thread."""
        # Build the window first, on the main thread, before any asyncio.
        self.prepare()

        # The asyncio loop reference is captured inside the bg thread so the
        # NSView's keyDown handler can post events back to it from the main
        # thread.
        loop_ready = threading.Event()

        def _bg():
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            self._asyncio_loop = loop
            self._key_events = asyncio.Queue()
            loop_ready.set()
            try:
                loop.run_until_complete(asyncio_main(*args))
            except Exception:
                pass
            finally:
                loop.close()
                self.schedule_quit()

        t = threading.Thread(target=_bg, daemon=True, name="durableplay-asyncio")
        t.start()
        loop_ready.wait()

        # SIGINT: Python's default handler doesn't fire while NSApp.run() owns
        # the main thread. Install a handler that asks asyncio to begin a
        # graceful shutdown; second SIGINT escalates to immediate exit.
        sigint_count = {"n": 0}

        def _sigint(signum, frame):
            sigint_count["n"] += 1
            if sigint_count["n"] >= 2:
                # User is hitting Ctrl+C twice — they want out NOW.
                import os
                os._exit(130)
            ev = self._shutdown_event
            loop = self._asyncio_loop
            if ev is not None and loop is not None:
                loop.call_soon_threadsafe(ev.set)
            else:
                self.schedule_quit()

        signal.signal(signal.SIGINT, _sigint)
        signal.signal(signal.SIGTERM, _sigint)

        # Now run AppKit's loop on the main thread.
        self._app.run()

    def schedule_quit(self) -> None:
        if self._app is None:
            return
        # Stopping NSApp must happen on the main thread.
        from AppKit import NSApp
        try:
            NSApp.performSelectorOnMainThread_withObject_waitUntilDone_(
                "terminate:", None, False
            )
        except Exception:
            pass


def _make_key_view_class(backend):
    """Build an NSView subclass whose keyDown_ posts into backend's asyncio queue.

    PyObjC turns a regular Python class inheriting from NSView into an
    Objective-C class automatically; method names ending in `_` become
    selectors with `:`. `acceptsFirstResponder` returning True is what
    lets us receive keyDown.
    """
    from AppKit import NSView

    class VLCKeyView(NSView):
        def acceptsFirstResponder(self):
            return True

        def keyDown_(self, event):
            try:
                ch = event.charactersIgnoringModifiers()
                code = event.keyCode()
            except Exception:
                return
            sym = _translate_key(ch, code)
            if sym is None:
                return
            loop = backend._asyncio_loop
            q = backend._key_events
            if loop is None or q is None:
                return
            loop.call_soon_threadsafe(q.put_nowait, sym)

    return VLCKeyView


def _enqueue(backend, event_str: str) -> None:
    """Helper used by main-thread Cocoa callbacks to push into the asyncio queue."""
    loop = backend._asyncio_loop
    q = backend._key_events
    if loop is None or q is None:
        return
    loop.call_soon_threadsafe(q.put_nowait, event_str)


def _build_toolbar(backend, win_w: float, height: float):
    """Build the bottom control bar: rewind / play-pause / forward / slider / time label.

    Returns an NSView. Targets are wired to a single _ToolbarTarget NSObject
    subclass kept alive on the backend so PyObjC won't garbage-collect it.
    """
    import objc
    from AppKit import (
        NSAttributedString,
        NSBezelStyleRegularSquare,
        NSButton,
        NSButtonTypeMomentaryPushIn,
        NSColor,
        NSFont,
        NSForegroundColorAttributeName,
        NSFontAttributeName,
        NSObject,
        NSSlider,
        NSTextField,
        NSTextAlignmentCenter,
        NSTextAlignmentRight,
        NSTimer,
        NSView,
        NSViewWidthSizable,
        NSViewMinXMargin,
    )
    from Foundation import NSMakeRect

    bar = NSView.alloc().initWithFrame_(NSMakeRect(0, 0, win_w, height))
    bg = NSView.alloc().initWithFrame_(NSMakeRect(0, 0, win_w, height))
    bg.setWantsLayer_(True)
    bg.layer().setBackgroundColor_(NSColor.colorWithWhite_alpha_(0.10, 1.0).CGColor())
    bg.setAutoresizingMask_(NSViewWidthSizable)
    bar.addSubview_(bg)

    # Define a target object that maps button/slider actions to backend events.
    class ToolbarTarget(NSObject):
        def initWithBackend_(self, b):
            self = objc.super(ToolbarTarget, self).init()
            if self is None:
                return None
            self._b = b
            self._slider = None
            self._label = None
            self._play_button = None
            self._dragging = False
            return self

        # NSControl actions look like rewindAction:(id)sender
        def rewindAction_(self, _sender):
            _enqueue(self._b, "rewind")

        def playPauseAction_(self, _sender):
            _enqueue(self._b, "space")

        def forwardAction_(self, _sender):
            _enqueue(self._b, "right")

        def fitAction_(self, _sender):
            _enqueue(self._b, "fit")

        def sliderAction_(self, sender):
            # NSSlider: continuous; we want one event when the user releases.
            # Use the sender's value directly. A good-enough heuristic:
            # always emit a seek_to:<ms> on every change (libVLC handles dups).
            try:
                ms = int(sender.doubleValue())
            except Exception:
                return
            _enqueue(self._b, f"seek_to:{ms}")

        def tick_(self, _timer):
            player = self._b._player
            if player is None or self._slider is None:
                return
            try:
                pos = int(player.get_time())
                length = int(player.get_length())
                paused = bool(player.is_paused())
            except Exception:
                return
            # Only update slider if user isn't dragging it (avoid fighting them).
            if not self._dragging:
                if length > 0:
                    self._slider.setMaxValue_(float(length))
                self._slider.setDoubleValue_(float(pos))
            # Time label.
            self._label.setStringValue_(f"{_fmt(pos)} / {_fmt(length) if length else '--:--'}")
            # Play/pause button glyph (preserve white attributed style).
            from AppKit import (
                NSAttributedString,
                NSColor,
                NSFont,
                NSForegroundColorAttributeName,
                NSFontAttributeName,
            )
            attrs = {
                NSForegroundColorAttributeName: NSColor.whiteColor(),
                NSFontAttributeName: NSFont.systemFontOfSize_(18.0),
            }
            glyph = "▶" if paused else "⏸"
            self._play_button.setAttributedTitle_(
                NSAttributedString.alloc().initWithString_attributes_(glyph, attrs)
            )

    target = ToolbarTarget.alloc().initWithBackend_(backend)
    backend._toolbar_target = target  # keep alive

    def mk_btn(title: str, x: float, w: float, action_name: str):
        b = NSButton.alloc().initWithFrame_(NSMakeRect(x, 6.0, w, height - 12.0))
        # Borderless / transparent — we draw glyphs as white attributed text.
        b.setBordered_(False)
        b.setButtonType_(NSButtonTypeMomentaryPushIn)
        font = NSFont.systemFontOfSize_(18.0)
        attrs = {
            NSForegroundColorAttributeName: NSColor.whiteColor(),
            NSFontAttributeName: font,
        }
        b.setAttributedTitle_(NSAttributedString.alloc().initWithString_attributes_(title, attrs))
        b.setTarget_(target)
        b.setAction_(action_name)
        return b

    pad = 8.0
    btn_w = 36.0
    rewind_btn = mk_btn("⏮", pad, btn_w, "rewindAction:")
    play_btn = mk_btn("▶", pad + btn_w + pad, btn_w, "playPauseAction:")
    fwd_btn = mk_btn("⏭", pad + 2 * (btn_w + pad), btn_w, "forwardAction:")
    bar.addSubview_(rewind_btn)
    bar.addSubview_(play_btn)
    bar.addSubview_(fwd_btn)

    label_w = 110.0
    fit_w = 36.0
    label_x = win_w - pad - label_w
    fit_x = label_x - pad - fit_w
    fit_btn = mk_btn("⤢", fit_x, fit_w, "fitAction:")
    fit_btn.setAutoresizingMask_(NSViewMinXMargin)
    bar.addSubview_(fit_btn)
    label = NSTextField.alloc().initWithFrame_(NSMakeRect(label_x, 12.0, label_w, height - 24.0))
    label.setBezeled_(False)
    label.setDrawsBackground_(False)
    label.setEditable_(False)
    label.setSelectable_(False)
    label.setTextColor_(NSColor.whiteColor())
    label.setStringValue_("00:00 / --:--")
    label.setAlignment_(NSTextAlignmentRight)
    # Anchor to the right edge: keep MinX flexible (= grows from left) so as
    # the bar widens the label slides right to follow it.
    label.setAutoresizingMask_(NSViewMinXMargin)
    bar.addSubview_(label)

    slider_x = pad + 3 * (btn_w + pad)
    slider_w = fit_x - slider_x - pad
    slider = NSSlider.alloc().initWithFrame_(NSMakeRect(slider_x, 10.0, slider_w, height - 20.0))
    slider.setMinValue_(0.0)
    slider.setMaxValue_(1.0)
    slider.setDoubleValue_(0.0)
    slider.setContinuous_(True)
    slider.setTarget_(target)
    slider.setAction_("sliderAction:")
    slider.setAutoresizingMask_(NSViewWidthSizable)
    bar.addSubview_(slider)

    target._slider = slider
    target._label = label
    target._play_button = play_btn

    # Periodic refresh on the main run loop.
    timer = NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
        0.25, target, "tick:", None, True
    )
    backend._toolbar_timer = timer

    return bar


def _fmt(ms: int) -> str:
    if ms <= 0:
        return "00:00"
    s = ms // 1000
    h, s = divmod(s, 3600)
    m, s = divmod(s, 60)
    return f"{h:02d}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def _make_app_delegate(backend):
    """NSApplication delegate that maps window-close to graceful shutdown."""
    from AppKit import NSObject

    class DurableplayDelegate(NSObject):
        def applicationShouldTerminateAfterLastWindowClosed_(self, _sender):
            return True

        def applicationWillTerminate_(self, _notification):
            ev = backend._shutdown_event
            loop = backend._asyncio_loop
            if ev is not None and loop is not None:
                try:
                    loop.call_soon_threadsafe(ev.set)
                except Exception:
                    pass

    return DurableplayDelegate


def _translate_key(chars: str, key_code: int) -> str | None:
    """Map an NSEvent character/keyCode pair to one of our symbolic keys."""
    if not chars:
        # Pure modifier keys produce an empty string — ignore.
        return None
    c = chars.lower()
    if c == " ":
        return KEY_SPACE
    if c == "q" or c == "\x1b":  # q or Escape
        return KEY_QUIT
    if c == "0":
        return KEY_REWIND
    if c == "f":
        return KEY_FIT
    # Arrow keys arrive as Unicode private-use codepoints, easier to match by keyCode.
    # macOS keyCodes: 123=left, 124=right.
    if key_code == 123:
        return KEY_LEFT
    if key_code == 124:
        return KEY_RIGHT
    return None


def get_backend(title: str = "durableplay") -> WindowBackend:
    if IS_MAC:
        return MacBackend(title=title)
    return DefaultBackend()
