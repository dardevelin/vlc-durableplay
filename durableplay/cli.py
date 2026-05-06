"""durableplay CLI — host and join.

  durableplay host PATH [--name NAME] [--password PW] [--relay WSS]
  durableplay join NAME PATH [--password PW] [--relay WSS]

PATH may be a file or a folder. If it's a folder, host plays the first
media file found; joiner scans for a file whose salted fingerprint
matches what the host announced.

Once running, all controls happen in the VLC window itself: play, pause,
and timeline scrubbing in VLC propagate to every connected peer.
Ctrl+C exits.
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import logging
import sys
from pathlib import Path

from .crypto import derive_key, salted_fingerprint
from .fingerprint import find_match_salted, fingerprint_file, pick_default_track
from .nostr import NostrRoom, gen_keypair
from .player import Player
from .protocol import KIND_TRACK, Hello, Track, to_json_dict
from .relays import DEFAULT_POOL, pick_primary
from .roomname import generate_room_name, room_name_to_tag
from .sync import Host, Peer
from .window import get_backend


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="durableplay")
    p.add_argument("--verbose", "-v", action="store_true")
    sub = p.add_subparsers(dest="cmd", required=True)

    h = sub.add_parser("host", help="Host a sync room")
    h.add_argument("path", type=Path, help="File or folder")
    h.add_argument("--name", help="Room name (default: auto-generated)")
    h.add_argument("--password", help="Room password (default: prompt)")
    h.add_argument("--relay", action="append", help="Relay URL (repeatable)")
    h.add_argument("--force-load-vlc", action="store_true",
                   help="Use the libVLC backend instead of mpv (requires durableplay[vlc])")

    j = sub.add_parser("join", help="Join an existing room")
    j.add_argument("name", help="Room name (e.g. 42-velvet-otter)")
    j.add_argument("path", type=Path, help="File or folder containing the file to play")
    j.add_argument("--password", help="Room password (default: prompt)")
    j.add_argument("--relay", action="append", help="Relay URL (repeatable)")
    j.add_argument("--force-load-vlc", action="store_true",
                   help="Use the libVLC backend instead of mpv (requires durableplay[vlc])")

    return p


def _resolve_password(arg: str | None) -> str:
    if arg:
        return arg
    return getpass.getpass("room password: ")


def _fmt_ms(ms: int) -> str:
    if ms <= 0:
        return "00:00"
    s = ms // 1000
    h, s = divmod(s, 3600)
    m, s = divmod(s, 60)
    return f"{h:02d}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


async def _status_loop(get_status) -> None:
    """Overwrite a single line every second with the current status."""
    try:
        while True:
            line = get_status()
            sys.stdout.write("\r\x1b[K" + line)
            sys.stdout.flush()
            await asyncio.sleep(1.0)
    except asyncio.CancelledError:
        sys.stdout.write("\n")
        sys.stdout.flush()
        raise


SEEK_STEP_MS = 10_000


def _toggle_fit(player, state: dict, backend) -> None:
    """Cycle the local player between fit (letterbox) and fill (crop).
    Local preference — not synced across peers."""
    state["fill"] = not state.get("fill", False)
    if state["fill"]:
        win = getattr(backend, "_window", None)
        try:
            frame = win.contentView().frame() if win is not None else None
        except Exception:
            frame = None
        if frame is not None:
            w = int(frame.size.width)
            h = int(frame.size.height)
            player.set_video_fill(w, h)
        else:
            player.set_video_fill(960, 540)
    else:
        player.set_video_fit()


async def _watch_player(player, shutdown: asyncio.Event) -> None:
    """If the player exits (e.g. user closed mpv's window), trigger shutdown."""
    proc = getattr(player, "_proc", None)
    if proc is None:
        return  # libvlc backend; window-close goes through NSApp delegate.
    while True:
        if proc.poll() is not None:
            shutdown.set()
            return
        await asyncio.sleep(0.5)


async def _shutdown_with_timeout(engine, room, player, backend) -> None:
    """Best-effort orderly cleanup, capped at 2s so a stuck WebSocket
    can't keep us alive forever. Always finishes by asking the GUI mainloop
    to terminate."""
    async def _cleanup():
        try:
            await engine.stop()
        except Exception:
            pass
        try:
            await room.close()
        except Exception:
            pass
        try:
            player.release()
        except Exception:
            pass
    try:
        await asyncio.wait_for(_cleanup(), timeout=2.0)
    except asyncio.TimeoutError:
        pass
    backend.schedule_quit()


async def _host_key_loop(backend, host, shutdown: asyncio.Event) -> None:
    q = backend.get_key_events()
    fit_state: dict = {}
    while True:
        key = await q.get()
        if key == "quit":
            shutdown.set()
            return
        if key == "space":
            if host.timeline.paused:
                await host.cmd_play()
            else:
                await host.cmd_pause()
        elif key == "left":
            current = host.player.get_time()
            await host.cmd_seek(max(0, current - SEEK_STEP_MS), host.timeline.paused)
        elif key == "right":
            current = host.player.get_time()
            await host.cmd_seek(current + SEEK_STEP_MS, host.timeline.paused)
        elif key == "rewind":
            await host.cmd_seek(0, host.timeline.paused)
        elif key == "fit":
            _toggle_fit(host.player, fit_state, backend)
        elif key.startswith("seek_to:"):
            try:
                ms = int(key.split(":", 1)[1])
            except ValueError:
                continue
            await host.cmd_seek(max(0, ms), host.timeline.paused)


async def _peer_key_loop(backend, peer, player, shutdown: asyncio.Event) -> None:
    q = backend.get_key_events()
    fit_state: dict = {}
    while True:
        key = await q.get()
        if key == "quit":
            shutdown.set()
            return
        if key == "space":
            await peer.request("pause" if not player.is_paused() else "play")
        elif key == "left":
            await peer.request("seek", max(0, player.get_time() - SEEK_STEP_MS))
        elif key == "right":
            await peer.request("seek", player.get_time() + SEEK_STEP_MS)
        elif key == "rewind":
            await peer.request("seek", 0)
        elif key == "fit":
            _toggle_fit(player, fit_state, backend)
        elif key.startswith("seek_to:"):
            try:
                ms = int(key.split(":", 1)[1])
            except ValueError:
                continue
            await peer.request("seek", max(0, ms))


async def _run_host(args, backend) -> None:
    password = _resolve_password(args.password)
    name = args.name or generate_room_name()
    room_tag = room_name_to_tag(name)
    relays = args.relay if args.relay else pick_primary(name, DEFAULT_POOL)
    room_key = derive_key(name, password)

    track_path = pick_default_track(args.path)
    print(f"indexing {track_path.name}…", flush=True)
    salted_fp = salted_fingerprint(fingerprint_file(track_path), room_key)

    sk, _ = gen_keypair()
    room = NostrRoom(relays=relays, room_id=room_tag, sk_hex=sk, room_key=room_key, on_message=_noop)
    await room.connect()

    player = Player(track_path, backend=backend, prefer=args.prefer)
    backend.set_player(player)
    host = Host(room=room, player=player, salted_fp=salted_fp)
    await host.start()

    await room.publish(to_json_dict(Track(salted_fp=salted_fp)))

    print()
    print(f"  room:    {name}")
    print(f"  file:    {track_path}")
    print(f"  primary: {relays[0]}")
    print()
    print("  share the room name + password with peers.")
    print("  click the video window first, then space=play/pause, ←/→=seek, q=quit")
    print()

    def status() -> str:
        pos = _fmt_ms(player.get_time())
        length = player.get_length()
        total = _fmt_ms(length) if length else "--:--"
        state = "paused" if player.is_paused() else "playing"
        peers = len(host.peers)
        return f"[{state}] {pos} / {total}  ·  {peers} peer{'s' if peers != 1 else ''}"

    shutdown = asyncio.Event()
    backend.set_shutdown_event(shutdown)
    status_task = asyncio.create_task(_status_loop(status))
    keys_task = asyncio.create_task(_host_key_loop(backend, host, shutdown))
    shutdown_task = asyncio.create_task(shutdown.wait())
    watch_task = asyncio.create_task(_watch_player(player, shutdown))
    try:
        done, pending = await asyncio.wait(
            [status_task, keys_task, shutdown_task, watch_task],
            return_when=asyncio.FIRST_COMPLETED,
        )
        for t in pending:
            t.cancel()
    except asyncio.CancelledError:
        pass
    finally:
        await _shutdown_with_timeout(host, room, player, backend)


async def _run_join(args, backend) -> None:
    password = _resolve_password(args.password)
    name = args.name
    room_tag = room_name_to_tag(name)
    relays = args.relay if args.relay else pick_primary(name, DEFAULT_POOL)
    room_key = derive_key(name, password)

    sk, _ = gen_keypair()
    room = NostrRoom(relays=relays, room_id=room_tag, sk_hex=sk, room_key=room_key, on_message=_noop)
    await room.connect()

    found_host: dict[str, str] = {}
    found_event = asyncio.Event()

    async def first_track(msg):
        if msg.payload.get("kind") == KIND_TRACK and "host_pubkey" not in found_host:
            found_host["host_pubkey"] = msg.sender_pubkey
            found_host["salted_fp"] = msg.payload["salted_fp"]
            found_event.set()

    room.on_message = first_track  # type: ignore[assignment]

    print(f"joining {name}…", flush=True)
    # Send a HELLO right away so the host re-broadcasts TRACK if they're
    # already running and we missed the original announcement.
    await room.publish(to_json_dict(Hello(pubkey=room.pubkey)))
    try:
        await asyncio.wait_for(found_event.wait(), timeout=30)
    except asyncio.TimeoutError:
        print("timed out waiting for the host (wrong password? host offline?)")
        await room.close()
        return

    host_pubkey = found_host["host_pubkey"]
    salted_fp = found_host["salted_fp"]
    print(f"host:    {host_pubkey[:12]}…")
    print(f"scanning {args.path} for matching file…", flush=True)
    match = find_match_salted(args.path, salted_fp, room_key)
    if not match:
        print(f"no file under {args.path} matches the host's track.")
        await room.close()
        return
    print(f"matched: {match}")
    print()
    print("  click the video window first, then space=play/pause, ←/→=seek, q=quit")
    print()

    peer = Peer(room=room, host_pubkey=host_pubkey)
    peer.salted_fp = salted_fp
    peer._track_event.set()
    room.on_message = peer._on_message  # type: ignore[assignment]

    player = Player(match, backend=backend, prefer=args.prefer)
    backend.set_player(player)
    peer.attach_player(player)

    def status() -> str:
        pos = _fmt_ms(player.get_time())
        length = player.get_length()
        total = _fmt_ms(length) if length else "--:--"
        state = "paused" if player.is_paused() else "playing"
        return f"[{state}] {pos} / {total}"

    shutdown = asyncio.Event()
    backend.set_shutdown_event(shutdown)
    status_task = asyncio.create_task(_status_loop(status))
    keys_task = asyncio.create_task(_peer_key_loop(backend, peer, player, shutdown))
    shutdown_task = asyncio.create_task(shutdown.wait())
    watch_task = asyncio.create_task(_watch_player(player, shutdown))
    try:
        done, pending = await asyncio.wait(
            [status_task, keys_task, shutdown_task, watch_task],
            return_when=asyncio.FIRST_COMPLETED,
        )
        for t in pending:
            t.cancel()
    except asyncio.CancelledError:
        pass
    finally:
        await _shutdown_with_timeout(peer, room, player, backend)


async def _noop(_msg):
    return


def main() -> None:
    args = _build_parser().parse_args()
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.WARNING,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    title = f"durableplay · {args.cmd}"
    # Default: mpv (own window, full chrome, no NSApp gymnastics).
    # --force-load-vlc opts into the libVLC backend with our own toolbar.
    args.prefer = "libvlc" if args.force_load_vlc else "mpv"
    if args.prefer == "libvlc":
        backend = get_backend(title=title)
    else:
        from .window import DefaultBackend
        backend = DefaultBackend()
    runner = _run_host if args.cmd == "host" else _run_join
    try:
        backend.run_main_loop(runner, args, backend)
    except KeyboardInterrupt:
        backend.schedule_quit()


if __name__ == "__main__":
    main()
