# durableplay

Synchronized media playback across the internet for peers who already have the
same local file. Open the same movie on three laptops; whoever clicks
play/pause/seek drives everyone.

- **No server to host.** Coordinates over public Nostr relays. Free.
- **No content on the wire.** Every payload is end-to-end encrypted; the file
  fingerprint is HMAC'd so relays can't tell what you're watching.
- **Wormhole-shaped UX.** A short room code (`42-velvet-otter`) plus a shared
  password is all your friends need.
- **Latency-aware.** Adaptive scheduling buffer; commands fire on a future
  shared timestamp so all peers act together. Pauses are sync barriers — they
  snap everyone back to the authoritative position.

## Install

Requires Python 3.11+ and [mpv](https://mpv.io) on `$PATH`.

```sh
# mpv
brew install mpv             # macOS
sudo apt install mpv         # Debian/Ubuntu
scoop install mpv            # Windows

# durableplay
pip install git+https://github.com/dardevelin/vlc-durableplay
```

## Quick start

Grab a small public-domain test clip (the [Sintel](https://durian.blender.org)
trailer):

```sh
mkdir -p ~/Videos/sintel
curl -L -o ~/Videos/sintel/sintel.mp4 \
  https://download.blender.org/durian/trailer/sintel_trailer-480p.mp4
```

**On the host's machine:**

```sh
durableplay host ~/Videos/sintel/sintel.mp4
```

This prints a room name and prompts for a password:

```
indexing sintel.mp4...

  room:    42-velvet-otter
  file:    /Users/you/Videos/sintel/sintel.mp4
  primary: wss://nos.lol

  share the room name + password with peers.
```

**On every other machine** — the file must already be present locally; pass
either the file or a folder containing it:

```sh
durableplay join 42-velvet-otter ~/Videos/sintel/
```

Joiner finds the matching file by salted fingerprint and opens mpv. Press
play/pause/seek in any window — all the others follow.

## How it stays in sync

Every peer subscribes to one Nostr room (a shared tag derived from the room
name). The host announces an authoritative timeline. Commands carry an
`executeAt` timestamp picked a few hundred milliseconds in the future,
adapted to the slowest peer's measured RTT, so all clients fire the action
together.

Drift is detected but **not corrected mid-playback** — a `set_time` nudge
every two seconds is more disruptive than the drift itself. Instead,
pause/seek/play are sync barriers: every command carries the authoritative
position and snaps everyone back when it fires.

## Privacy model

The room name is not secret (it's just a relay tag, like a wormhole code).
The **password is the trust boundary**:

- It derives a Fernet key via HKDF-SHA256.
- Every payload is encrypted before it touches the relay.
- The file's salted fingerprint on the wire is `HMAC(password, raw_fp)` — an
  outside observer can't correlate it against a known-content database.

Wrong password → payloads fail to decrypt → peer silently drops everything.

## Optional: libVLC backend

The project started as a libVLC + custom-toolbar app before mpv was added.
That backend is still available for users who prefer it or can't install mpv:

```sh
pip install "git+https://github.com/dardevelin/vlc-durableplay#egg=durableplay[vlc]"

durableplay host file.mp4 --force-load-vlc
durableplay join CODE folder/ --force-load-vlc
```

The libVLC backend draws its own minimal toolbar (rewind / play-pause /
forward / slider / time / fit). It works on macOS via PyObjC and on
Linux/Windows via libVLC's self-managed window.

## Key bindings (libVLC backend only)

mpv's own UI handles these natively. The libVLC toolbar adds:

| key | action |
| --- | --- |
| space | play / pause |
| ← / → | seek -10s / +10s |
| 0 | rewind to start |
| f | toggle fit ↔ fill |
| q / Esc | quit |

## Architecture

```
durableplay/
├── cli.py             entry point: host / join
├── nostr.py           encrypted, signed event transport
├── crypto.py          Fernet payload encryption + HMAC fingerprints
├── relays.py          deterministic per-room primary + fallback chain
├── roomname.py        wormhole-style "NN-adj-noun" codes
├── fingerprint.py     sampled file hash + folder match
├── protocol.py        wire message kinds and drift thresholds
├── clock.py           PeerOffset / PeerRtt / room scheduling buffer
├── sync.py            Host and Peer engines (timeline, scheduling, drift)
├── player.py          factory: mpv (default) or libVLC (opt-in)
├── player_mpv.py      mpv subprocess + JSON IPC
├── player_libvlc.py   python-vlc wrapper, with event hooks
└── window.py          macOS NSWindow / control bar (libVLC backend only)
```

## Limits

- **Same file required on every peer.** durableplay only syncs *control state*;
  it doesn't ship the media.
- **Three relays default to public infrastructure.** Override with
  `--relay wss://your.relay`. The room password keeps content private even on
  shared relays.
- **mpv must already be installed.** The package can't bundle it.

## Develop

```sh
git clone https://github.com/dardevelin/vlc-durableplay
cd vlc-durableplay
python3.13 -m venv .venv
.venv/bin/pip install -e .

# Optional: libVLC backend (adds python-vlc + pyobjc on macOS)
.venv/bin/pip install -e ".[vlc]"

# Run E2E tests against a live public Nostr relay
.venv/bin/python -m tests.test_e2e
.venv/bin/python -m tests.test_multipeer
```

Two integration tests exercise host + 1 peer and host + 2 peers respectively
through a real public relay. They use a `FakePlayer` so they don't need mpv
or a video file.

## License

MIT — see [LICENSE](LICENSE).
