"""Viewer side of the vendor's media relay.

The relay sends video to the address that a JSON ``sync`` came from. Each datagram is one
RTP-like record, encrypted like the records that the camera sends.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import hashlib
import json
import logging
import time

from .local.media import RecordDecoder, VideoPacket, VideoTimeline

_LOGGER = logging.getLogger(__name__)

SYNC_INTERVAL = 2.0
HEARTBEAT_INTERVAL = 5.0
_HEADER = 12
_REORDER_WINDOW = 8
_MAX_SEQUENCE_JUMP = 512
_NET_MODE_RELAY = 1


class ReorderBuffer:
    """Puts records back in sequence order and tells where some are missing."""

    def __init__(self) -> None:
        self._next: int | None = None
        self._pending: dict[int, bytes] = {}

    def push(self, record: bytes) -> list[tuple[bytes, bool]]:
        """Add a record; return those that are due, each with a flag for a gap before it."""
        sequence = int.from_bytes(record[2:4], "big")
        if self._next is None:
            self._next = sequence
        ahead = (sequence - self._next) & 0xFFFF
        lost = False
        if _MAX_SEQUENCE_JUMP <= ahead < 0x10000 - _MAX_SEQUENCE_JUMP:
            self._pending.clear()
            self._next = sequence
            lost = True
        elif ahead >= _MAX_SEQUENCE_JUMP:
            return []
        self._pending[sequence] = record
        if len(self._pending) > _REORDER_WINDOW:
            expected = self._next
            self._next = min(self._pending, key=lambda key: (key - expected) & 0xFFFF)
            lost = True
        due = []
        while (record_due := self._pending.pop(self._next, None)) is not None:
            due.append((record_due, lost))
            lost = False
            self._next = (self._next + 1) & 0xFFFF
        return due


class _Protocol(asyncio.DatagramProtocol):
    def __init__(self, on_datagram: Callable[[bytes], None] | None = None) -> None:
        self._on_datagram = on_datagram

    def datagram_received(self, data: bytes, addr: tuple) -> None:
        if self._on_datagram:
            self._on_datagram(data)

    def error_received(self, exc: OSError) -> None:
        _LOGGER.debug("Relay socket error: %s", exc)


class RelayViewer:
    """Receives the video of one relay session."""

    def __init__(
        self,
        *,
        host: str,
        video_port: int,
        speak_port: int,
        pk: bytes,
        app_udid: str,
        camera_udid: str,
        socket_key: str,
        on_video: Callable[[VideoPacket], None],
    ) -> None:
        self._host = host
        self._video_port = video_port
        self._speak_port = speak_port
        self._decoder = RecordDecoder(pk)
        self._on_video = on_video
        self._reorder = ReorderBuffer()
        self._timeline = VideoTimeline()
        self._request = {"udid": app_udid, "peer": camera_udid, "type": "udp"}
        self._key = "0" + hashlib.md5(f"{socket_key}{app_udid}sync".encode()).hexdigest()
        self._transports: list[asyncio.DatagramTransport] = []
        self._task: asyncio.Task | None = None
        self._bytes = 0
        self.last_media_at = time.monotonic()

    async def start(self) -> None:
        loop = asyncio.get_running_loop()
        try:
            for port, handler in (
                (self._video_port, self._on_datagram),
                (self._speak_port, None),
            ):
                transport, _ = await loop.create_datagram_endpoint(
                    lambda handler=handler: _Protocol(handler),
                    remote_addr=(self._host, port),
                )
                self._transports.append(transport)
        except BaseException:
            await self.stop()
            raise
        self._task = asyncio.create_task(self._keep_alive())

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        while self._transports:
            self._transports.pop().close()

    async def _keep_alive(self) -> None:
        video, speak = self._transports
        heartbeat_at = 0.0
        while True:
            self._send(video, {"cmd": "sync", **self._request, "from": 1, "k": self._key})
            now = time.monotonic()
            if self._bytes and now >= heartbeat_at:
                heartbeat_at = now + HEARTBEAT_INTERVAL
                self._send(
                    speak,
                    {
                        "cmd": "rdsession-heartbeat",
                        **self._request,
                        "net_mode": _NET_MODE_RELAY,
                        "speed": int(self._bytes / 1024 / HEARTBEAT_INTERVAL),
                        "packet_loss": 0.0,
                    },
                )
                self._bytes = 0
            await asyncio.sleep(SYNC_INTERVAL)

    @staticmethod
    def _send(transport: asyncio.DatagramTransport, message: dict) -> None:
        transport.sendto(json.dumps(message, separators=(",", ":")).encode())

    def _on_datagram(self, data: bytes) -> None:
        if len(data) <= _HEADER or data[0] != 0x80:
            return
        now = time.monotonic()
        self._bytes += len(data)
        for record, lost in self._reorder.push(data):
            decoded = self._decoder.decode(record)
            if decoded is None:
                self._timeline.resync()
                continue
            self.last_media_at = now
            if lost:
                self._timeline.resync()
            for packet in self._timeline.push(*decoded, now):
                self._on_video(packet)
