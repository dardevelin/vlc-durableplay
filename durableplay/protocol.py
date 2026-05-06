"""Wire-level message types for durableplay.

Six message kinds, three drift regimes. Everything is JSON-serializable
and rides inside Nostr event `content`.

Authoritative time is the host's clock. Each peer maintains an offset
estimated from PING/PONG against the host. Commands carry `executeAt`
in *host time*; peers convert to local time using their offset.
"""

from __future__ import annotations

from dataclasses import dataclass, asdict
from typing import Literal


KIND_PING = "ping"
KIND_PONG = "pong"
KIND_PLAY = "play"
KIND_PAUSE = "pause"
KIND_SEEK = "seek"
KIND_REPORT = "report"
KIND_REQUEST = "request"
KIND_HELLO = "hello"
KIND_TRACK = "track"

DRIFT_IGNORE_MS = 150
DRIFT_NUDGE_MS = 1000
DRIFT_SUSTAINED_SAMPLES = 3

DEFAULT_BUFFER_FLOOR_MS = 200
DEFAULT_BUFFER_CAP_MS = 600
DEFAULT_JITTER_MULTIPLIER = 2.0

REPORT_INTERVAL_S = 2.0
PING_INTERVAL_S = 5.0
RTT_WINDOW = 10


@dataclass
class Ping:
    host_time_ms: int
    kind: str = KIND_PING


@dataclass
class Pong:
    host_time_ms: int
    client_received_ms: int
    client_replied_ms: int
    kind: str = KIND_PONG


@dataclass
class Play:
    execute_at_ms: int
    media_position_ms: int
    kind: str = KIND_PLAY


@dataclass
class Pause:
    execute_at_ms: int
    media_position_ms: int
    kind: str = KIND_PAUSE


@dataclass
class Seek:
    execute_at_ms: int
    media_position_ms: int
    paused: bool
    kind: str = KIND_SEEK


@dataclass
class Report:
    host_time_ms: int
    media_position_ms: int
    paused: bool
    kind: str = KIND_REPORT


@dataclass
class Request:
    """Peer asking the host to schedule a command. Host re-broadcasts authoritatively."""
    action: Literal["play", "pause", "seek"]
    media_position_ms: int
    kind: str = KIND_REQUEST


@dataclass
class Hello:
    """Sent by a peer on join so the host knows to start pinging it."""
    pubkey: str
    kind: str = KIND_HELLO


@dataclass
class Track:
    """Host announces the current track via its salted fingerprint.

    Joiners scan their target file/folder for a file whose own salted
    fingerprint matches; that file is what they open in VLC.
    No filename, no size — nothing the relay can correlate.
    """
    salted_fp: str
    kind: str = KIND_TRACK


def to_json_dict(msg) -> dict:
    return asdict(msg)
