"""Minimal Nostr client for durableplay.

Implements just enough of NIP-01 to publish and subscribe to ephemeral
events tagged by room id. Uses BIP-340 Schnorr signatures via coincurve.

Why ephemeral kind (20000-29999): relays MUST NOT store these events,
which is what we want for transient playback-control traffic.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import secrets
from dataclasses import dataclass
from typing import Awaitable, Callable

import websockets
from coincurve import PrivateKey, PublicKeyXOnly

from .clock import now_ms
from .crypto import decrypt_payload, encrypt_payload

log = logging.getLogger(__name__)

# Ephemeral event kind for durableplay sync traffic.
EVENT_KIND = 20815

# Tag name we filter on for room membership.
ROOM_TAG = "d"


def gen_keypair() -> tuple[str, str]:
    """Return (sk_hex, pk_hex). pk is x-only (32 bytes)."""
    sk = PrivateKey(secrets.token_bytes(32))
    pk_xonly = PublicKeyXOnly.from_secret(sk.secret).format().hex()
    return sk.to_hex(), pk_xonly


def pubkey_of(sk_hex: str) -> str:
    sk = PrivateKey.from_hex(sk_hex)
    return PublicKeyXOnly.from_secret(sk.secret).format().hex()


def _event_id(pubkey: str, created_at: int, kind: int, tags: list, content: str) -> str:
    """NIP-01: id = sha256 of canonical serialization."""
    serialized = json.dumps(
        [0, pubkey, created_at, kind, tags, content],
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(serialized.encode()).hexdigest()


def _sign_event(sk_hex: str, room_id: str, content: str) -> dict:
    sk = PrivateKey.from_hex(sk_hex)
    pubkey = PublicKeyXOnly.from_secret(sk.secret).format().hex()
    created_at = int(now_ms() / 1000)
    tags = [[ROOM_TAG, room_id]]
    eid = _event_id(pubkey, created_at, EVENT_KIND, tags, content)
    sig = sk.sign_schnorr(bytes.fromhex(eid), aux_randomness=os.urandom(32)).hex()
    return {
        "id": eid,
        "pubkey": pubkey,
        "created_at": created_at,
        "kind": EVENT_KIND,
        "tags": tags,
        "content": content,
        "sig": sig,
    }


def _verify_event(event: dict) -> bool:
    try:
        eid = _event_id(
            event["pubkey"],
            event["created_at"],
            event["kind"],
            event["tags"],
            event["content"],
        )
        if eid != event["id"]:
            return False
        pk = PublicKeyXOnly(bytes.fromhex(event["pubkey"]))
        return pk.verify(bytes.fromhex(event["sig"]), bytes.fromhex(eid))
    except Exception:
        return False


@dataclass
class IncomingMessage:
    sender_pubkey: str
    payload: dict
    received_ms: int


MessageHandler = Callable[[IncomingMessage], Awaitable[None]]


UNHEALTHY_COOLDOWN_MS = 30_000


class NostrRoom:
    """One WebSocket per relay; subscribes to the room tag on all of them;
    publishes via the deterministic primary with health-aware fallback.

    `relays[0]` is the primary (chosen by `relays.pick_primary` from the
    room name, so all peers in a room select the same primary without
    coordination). Subsequent entries are fallbacks in deterministic order.
    """

    def __init__(
        self,
        relays: list[str],
        room_id: str,
        sk_hex: str,
        room_key: bytes,
        on_message: MessageHandler,
    ):
        if not relays:
            raise ValueError("at least one relay required")
        self.relays = relays
        self.room_id = room_id
        self.sk_hex = sk_hex
        self.pubkey = pubkey_of(sk_hex)
        self.room_key = room_key
        self.on_message = on_message
        self._sub_id = secrets.token_hex(8)
        self._sockets: dict[str, websockets.ClientConnection] = {}
        self._tasks: list[asyncio.Task] = []
        # Per-relay "unhealthy until" timestamp (ms). 0 means healthy.
        self._unhealthy_until: dict[str, int] = {}

    @property
    def primary(self) -> str:
        return self.relays[0]

    def _is_healthy(self, relay: str) -> bool:
        return self._unhealthy_until.get(relay, 0) <= now_ms()

    def _mark_unhealthy(self, relay: str, reason: str) -> None:
        self._unhealthy_until[relay] = now_ms() + UNHEALTHY_COOLDOWN_MS
        log.warning("marking %s unhealthy for %ds: %s",
                    relay, UNHEALTHY_COOLDOWN_MS // 1000, reason)

    def _next_publish_relay(self) -> str | None:
        """Pick the highest-priority healthy connected relay."""
        for r in self.relays:
            if r in self._sockets and self._is_healthy(r):
                return r
        # All marked unhealthy — use the primary anyway as a last resort,
        # better to try than to drop the message entirely.
        for r in self.relays:
            if r in self._sockets:
                self._unhealthy_until[r] = 0  # reset, give it another chance
                return r
        return None

    async def connect(self, timeout_s: float = 5.0) -> None:
        """Connect to all relays in parallel; tolerate any subset failing."""

        async def _one(relay: str):
            try:
                ws = await asyncio.wait_for(
                    websockets.connect(relay, ping_interval=20, ping_timeout=10),
                    timeout=timeout_s,
                )
                self._sockets[relay] = ws
                self._tasks.append(asyncio.create_task(self._reader(relay, ws)))
                req = ["REQ", self._sub_id, {"kinds": [EVENT_KIND], f"#{ROOM_TAG}": [self.room_id]}]
                await ws.send(json.dumps(req))
                log.info("connected to %s", relay)
            except Exception as e:
                log.warning("relay %s unreachable: %s", relay, e)

        await asyncio.gather(*(_one(r) for r in self.relays), return_exceptions=True)
        if not self._sockets:
            raise RuntimeError("no relays reachable")

    async def close(self) -> None:
        for t in self._tasks:
            t.cancel()
        for ws in self._sockets.values():
            try:
                await ws.close()
            except Exception:
                pass

    async def publish(self, payload: dict) -> None:
        """Encrypt + sign payload, send to the primary relay (or next healthy fallback).

        Rate-limit responses or socket errors flip a relay unhealthy for 30s and
        we retry on the next entry in the deterministic chain. Recipients
        subscribe to all relays so they pick up whichever one we used.
        """
        ciphertext = encrypt_payload(self.room_key, payload)
        event = _sign_event(self.sk_hex, self.room_id, ciphertext)
        msg = json.dumps(["EVENT", event])
        attempts = 0
        max_attempts = max(1, len(self._sockets))
        while attempts < max_attempts:
            relay = self._next_publish_relay()
            if relay is None:
                log.warning("no healthy relays for publish kind=%s", payload.get("kind"))
                return
            ws = self._sockets[relay]
            try:
                await ws.send(msg)
                log.debug("publish kind=%s eid=%s via %s",
                          payload.get("kind"), event["id"][:12], relay)
                return
            except Exception as e:
                self._mark_unhealthy(relay, f"send error: {e}")
                attempts += 1

    async def _reader(self, relay: str, ws: websockets.ClientConnection) -> None:
        async for raw in ws:
            try:
                frame = json.loads(raw)
            except Exception:
                continue
            if not isinstance(frame, list) or not frame:
                continue
            tag = frame[0]
            if tag == "EVENT" and len(frame) >= 3:
                event = frame[2]
                if not _verify_event(event):
                    continue
                if event["pubkey"] == self.pubkey:
                    continue  # ignore our own echoes
                payload = decrypt_payload(self.room_key, event["content"])
                if payload is None:
                    # wrong password, or someone else's room sharing the tag
                    continue
                await self.on_message(
                    IncomingMessage(
                        sender_pubkey=event["pubkey"],
                        payload=payload,
                        received_ms=now_ms(),
                    )
                )
            elif tag == "NOTICE":
                log.info("relay %s notice: %s", relay, frame[1:])
            elif tag == "OK" and len(frame) >= 4:
                # ["OK", event_id, accepted, reason]
                accepted, reason = frame[2], frame[3]
                if not accepted:
                    self._mark_unhealthy(relay, f"event rejected: {reason}")
                else:
                    log.debug("relay %s accepted %s", relay, frame[1][:12])
            elif tag == "CLOSED":
                log.warning("relay %s CLOSED: %s", relay, frame[1:])
            # EOSE ignored
