"""Viewer side of the vendor's media relay.

The relay has a port for video and one for audio, and sends the media of a port to the address
that a JSON ``sync`` came from. Each datagram is one RTP-like record, encrypted like the records
that the camera sends.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import hashlib
import json
import logging
import time

from .local.media import (
    AudioPacket,
    RecordDecoder,
    UnknownAudioReport,
    VideoPacket,
    VideoTimeline,
)

_LOGGER = logging.getLogger(__name__)

SYNC_INTERVAL = 2.0
# Shorter than an RTSP client waits for the first sound.
AUDIO_RETRY_INTERVAL = 0.5
HEARTBEAT_INTERVAL = 5.0
_HEADER = 12
_REORDER_WINDOW = 8
_MAX_SEQUENCE_JUMP = 512
_NET_MODE_RELAY = 1
_SYNC_VIDEO, _SYNC_AUDIO = 1, 2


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
    """Receives the video and audio of one relay session.

    The sessions of one stream share a timeline. Without a usable audio port only video is
    received.
    """

    def __init__(
        self,
        *,
        host: str,
        video_port: int,
        audio_port: int | str | None,
        speak_port: int,
        pk: bytes,
        app_udid: str,
        camera_udid: str,
        socket_key: str,
        timeline: VideoTimeline,
        unknown_audio: UnknownAudioReport,
        on_video: Callable[[VideoPacket], None],
        on_audio: Callable[[AudioPacket], None],
    ) -> None:
        self._host = host
        self._video_port = video_port
        self._audio_port = audio_port
        self._speak_port = speak_port
        self._decoder = RecordDecoder(pk)
        self._on_video = on_video
        self._on_audio = on_audio
        self._reorder = ReorderBuffer()
        self._timeline = timeline
        self._unknown_audio = unknown_audio
        self._request = {"udid": app_udid, "peer": camera_udid, "type": "udp"}
        self._key = "0" + hashlib.md5(f"{socket_key}{app_udid}sync".encode()).hexdigest()
        self._transports: list[asyncio.DatagramTransport] = []
        self._has_video = False
        self._has_audio = False
        self._tasks: list[asyncio.Task] = []
        self.receives_audio = False
        self._bytes = 0
        self.last_media_at = time.monotonic()

    async def start(self) -> None:
        self._timeline.restart()
        try:
            video = await self._connect(self._video_port, self._on_video_datagram)
            speak = await self._connect(self._speak_port)
            audio = await self._connect_audio()
        except BaseException:
            await self.stop()
            raise
        self._tasks.append(asyncio.create_task(self._keep_video(video, speak)))
        if audio:
            self.receives_audio = True
            self._tasks.append(asyncio.create_task(self._keep_audio(audio)))

    async def _connect_audio(self) -> asyncio.DatagramTransport | None:
        """Open the audio port; the video does without it."""
        try:
            port = int(self._audio_port or 0)
            return await self._connect(port, self._on_audio_datagram) if port else None
        except (TypeError, ValueError, OverflowError, OSError) as err:
            _LOGGER.warning(
                "Cannot open the audio port of the relay, the live view has no sound: %s",
                type(err).__name__,
            )
            return None

    async def _connect(
        self, port: int, on_datagram: Callable[[bytes], None] | None = None
    ) -> asyncio.DatagramTransport:
        transport, _ = await asyncio.get_running_loop().create_datagram_endpoint(
            lambda: _Protocol(on_datagram), remote_addr=(self._host, port)
        )
        self._transports.append(transport)
        return transport

    async def stop(self) -> None:
        tasks, self._tasks = self._tasks, []
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        while self._transports:
            self._transports.pop().close()

    async def _keep_audio(self, audio: asyncio.DatagramTransport) -> None:
        while True:
            self._send_sync(audio, _SYNC_AUDIO)
            await asyncio.sleep(SYNC_INTERVAL if self._has_audio else AUDIO_RETRY_INTERVAL)

    async def _keep_video(
        self, video: asyncio.DatagramTransport, speak: asyncio.DatagramTransport
    ) -> None:
        heartbeat_at = 0.0
        while True:
            self._send_sync(video, _SYNC_VIDEO)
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

    def _send_sync(self, transport: asyncio.DatagramTransport, kind: int) -> None:
        self._send(transport, {"cmd": "sync", **self._request, "from": kind, "k": self._key})

    @staticmethod
    def _send(transport: asyncio.DatagramTransport, message: dict) -> None:
        transport.sendto(json.dumps(message, separators=(",", ":")).encode())

    def _on_video_datagram(self, data: bytes) -> None:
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
            self._has_video = True
            if lost:
                self._timeline.resync()
            for packet in self._timeline.push(*decoded, now):
                self._on_video(packet)

    def _on_audio_datagram(self, data: bytes) -> None:
        """Deliver a frame; the timeline drops a repeated one and one that comes out of order."""
        if len(data) <= _HEADER or data[0] != 0x80:
            return
        self._has_audio = True
        decoded = self._decoder.decode_audio(data)
        if decoded:
            if packet := self._timeline.place_audio(*decoded):
                self._on_audio(packet)
        # Valid video proves that the key is right, so the record is no noise.
        elif self._has_video:
            self._unknown_audio.check(self._decoder, data)
