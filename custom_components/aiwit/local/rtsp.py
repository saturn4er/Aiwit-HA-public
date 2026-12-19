"""Fan-out of the live stream and an RTSP 1.0 server for it."""
from __future__ import annotations

import asyncio
import base64
import contextlib
import logging
import secrets
import struct
import time
from collections import deque
from collections.abc import AsyncIterator, Callable, Coroutine, Iterator
from contextlib import contextmanager
from urllib.parse import urlsplit
from weakref import WeakSet

from .dns import is_local_client
from .media import (
    NAL_FU_A,
    NAL_IDR,
    NAL_PPS,
    NAL_SPS,
    NAL_STAP_A,
    AudioPacket,
    VideoPacket,
    split_stap,
    starts_keyframe,
)

_LOGGER = logging.getLogger(__name__)

_START_CODE = b"\x00\x00\x00\x01"
_LIVE_WINDOW = 3.0
_IDLE_TIMEOUT = 5.0
_MAX_GOP_PACKETS = 4000
_MAX_QUEUE_PACKETS = 8000
_MAX_QUEUE_TICKS = 10 * 90_000

_DESCRIBE_TIMEOUT = 30.0
_AUDIO_TIMEOUT = 1.5
_AUDIO_FRAME = 1024 * 90_000 // 8000  # 128 ms in ticks
_MAX_AUDIO_LAG = 45_000
_SILENCE = bytes.fromhex("01182007")  # AAC-LC, 8 kHz, mono
_REQUEST_TIMEOUT = 60.0
_WRITE_TIMEOUT = 10.0
_MAX_BODY = 64 * 1024
_MAX_CLIENTS = 16
_VIDEO, _AUDIO = 0, 1  # track IDs
_PAYLOAD_TYPES = {_VIDEO: 96, _AUDIO: 97}
_VIDEO_CLOCK = 90_000
_AUDIO_CLOCK = 8000
_REPORT_INTERVAL = 5 * _VIDEO_CLOCK
_NTP_EPOCH = 2_208_988_800  # seconds from 1900 to 1970
_CNAME = b"aiwit"
_AUDIO_SDP = (
    "m=audio 0 RTP/AVP 97",
    f"a=rtpmap:97 MPEG4-GENERIC/{_AUDIO_CLOCK}/1",
    # 1588 is the AudioSpecificConfig of AAC-LC, 8 kHz, mono.
    "a=fmtp:97 streamtype=5;profile-level-id=1;mode=AAC-hbr;sizelength=13;"
    "indexlength=3;indexdeltalength=3;config=1588",
    f"a=control:trackID={_AUDIO}",
)
_METHODS = "OPTIONS, DESCRIBE, SETUP, PLAY, TEARDOWN, GET_PARAMETER"
_REASONS = {
    200: "OK",
    400: "Bad Request",
    404: "Not Found",
    454: "Session Not Found",
    455: "Method Not Valid in This State",
    461: "Unsupported Transport",
    501: "Not Implemented",
    503: "Service Unavailable",
}


type MediaPacket = VideoPacket | AudioPacket


def _ticks_between(start: int, end: int) -> int:
    """Signed distance of two 32-bit timestamps."""
    return ((end - start + 0x80000000) & 0xFFFFFFFF) - 0x80000000


class _Subscription:
    """Bounded packet queue of one consumer; ends when the camera goes silent."""

    def __init__(self, hub: VideoHub, backlog: list[MediaPacket]) -> None:
        self._hub = hub
        self._queue = deque(backlog)
        self._wakeup = asyncio.Event()
        self._created = time.monotonic()
        self.waiting_for_keyframe = not backlog

    @property
    def next_timestamp(self) -> int | None:
        return self._queue[0].timestamp if self._queue else None

    def offer(self, packets: list[MediaPacket]) -> None:
        self._queue.extend(packets)
        span = _ticks_between(self._queue[0].timestamp, self._queue[-1].timestamp)
        if len(self._queue) > _MAX_QUEUE_PACKETS or (
            len(self._queue) > len(packets) and span > _MAX_QUEUE_TICKS
        ):
            self._queue.clear()
            self.waiting_for_keyframe = True
        self._wakeup.set()

    def __aiter__(self) -> _Subscription:
        return self

    async def __anext__(self) -> MediaPacket:
        while not self._queue:
            self._wakeup.clear()
            deadline = max(self._created, self._hub.last_packet_at) + self._hub.idle_timeout
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise StopAsyncIteration
            try:
                await asyncio.wait_for(self._wakeup.wait(), remaining)
            except TimeoutError:
                continue
        return self._queue.popleft()


class VideoHub:
    """Keeps the parameter sets and the current GOP, and feeds subscribers.

    Only video decides whether the stream is live and where a subscriber starts. Once the
    camera has sent sound, the sound has no pauses: silence keeps it close behind the video.
    """

    def __init__(self, *, idle_timeout: float = _IDLE_TIMEOUT) -> None:
        self.idle_timeout = idle_timeout
        self.last_packet_at = float("-inf")
        self._sps: bytes | None = None
        self._pps: bytes | None = None
        self._gop: list[MediaPacket] = []
        self._gop_has_idr = False
        self._idr: bytearray | None = None
        self._last: VideoPacket | None = None
        self._keyframe: bytes | None = None
        self._subscribers: WeakSet[_Subscription] = WeakSet()
        self._ready = asyncio.Event()
        self._has_audio = False
        self._expects_audio = True
        self._is_mute = False
        self._next_audio: int | None = None  # timestamp after the last frame of the sound
        self._fills_pause = False
        self._audio_arrived = asyncio.Event()
        self._aborted = False
        self._viewers = 0

    @property
    def viewer_count(self) -> int:
        """Clients that are playing or waiting for the stream to start."""
        return self._viewers

    @contextmanager
    def viewer(self) -> Iterator[None]:
        """Count a client as a viewer for the duration of the context."""
        self._viewers += 1
        try:
            yield
        finally:
            self._viewers -= 1

    @property
    def is_live(self) -> bool:
        return time.monotonic() - self.last_packet_at < _LIVE_WINDOW

    @property
    def last_keyframe(self) -> bytes | None:
        return self._keyframe

    @property
    def parameter_sets(self) -> tuple[bytes, bytes] | None:
        if self._sps is None or self._pps is None:
            return None
        return self._sps, self._pps

    async def wait_ready(self, timeout: float) -> bool:
        """Wait until a subscriber would start at a keyframe right away."""
        if self.is_live and self._gop_has_idr:
            return True
        self._ready.clear()
        self._aborted = False
        try:
            await asyncio.wait_for(self._ready.wait(), timeout)
        except TimeoutError:
            return False
        return not self._aborted

    @property
    def has_audio(self) -> bool:
        """Whether the camera has ever sent sound."""
        return self._has_audio

    def expect_audio(self, expected: bool) -> None:
        """Tell whether the current session can bring sound."""
        self._expects_audio = expected

    async def wait_audio(self, timeout: float) -> bool:
        """Wait for the first sound of the camera; only one wait lasts the full timeout."""
        if self._expects_audio and not self._has_audio and not self._is_mute:
            try:
                await asyncio.wait_for(self._audio_arrived.wait(), timeout)
            except TimeoutError:
                self._is_mute = True
        return self._has_audio

    def abort_waiting(self) -> None:
        """Tell everyone who waits for the stream that it will not start."""
        self._aborted = True
        self._ready.set()

    def subscribe(self) -> _Subscription:
        backlog = list(self._gop) if self.is_live and self._gop_has_idr else []
        subscription = _Subscription(self, backlog)
        self._subscribers.add(subscription)
        return subscription

    def push(self, pkt: VideoPacket) -> None:
        if not pkt.payload:
            return
        if not self.is_live:
            self._gop = []
            self._gop_has_idr = False
            self._fills_pause = False
            self._next_audio = pkt.timestamp if self._has_audio else None
        self.last_packet_at = time.monotonic()
        last, self._last = self._last, pkt
        unit_start = last is None or last.marker or last.timestamp != pkt.timestamp
        if unit_start:
            self._idr = None
            if starts_keyframe(pkt.payload):
                self._gop = []
                self._gop_has_idr = False

        has_idr = self._inspect(pkt)
        keyframe_started = has_idr and not self._gop_has_idr and self.parameter_sets is not None
        if keyframe_started:
            self._gop_has_idr = True
            if not self._gop:
                self._gop.append(self._parameter_packet(pkt.timestamp))
        if self._gop or (unit_start and starts_keyframe(pkt.payload)):
            self._gop.append(pkt)
        if len(self._gop) > _MAX_GOP_PACKETS:
            self._gop = []
            self._gop_has_idr = False

        for subscriber in list(self._subscribers):
            if not subscriber.waiting_for_keyframe:
                subscriber.offer([pkt])
            elif keyframe_started:
                subscriber.waiting_for_keyframe = False
                subscriber.offer(self._gop)
        if keyframe_started:
            self._aborted = False
            self._ready.set()
        self._fill_pause(pkt.timestamp, _MAX_AUDIO_LAG)

    def push_audio(self, pkt: AudioPacket) -> None:
        if not self.is_live:
            return
        if self._fills_pause and _ticks_between(self._next_audio, pkt.timestamp) < 0:
            return
        self._has_audio = True
        self._fill_pause(pkt.timestamp, _AUDIO_FRAME - 1)
        self._fills_pause = False
        self._next_audio = pkt.timestamp + _AUDIO_FRAME & 0xFFFFFFFF
        self._audio_arrived.set()
        self._add_audio(pkt)

    def _fill_pause(self, timestamp: int, max_lag: int) -> None:
        """Add silence until the sound is at most max_lag ticks behind a timestamp."""
        if self._next_audio is None:
            return
        while _ticks_between(self._next_audio, timestamp) > max_lag:
            self._fills_pause = True
            self._add_audio(AudioPacket(_SILENCE, self._next_audio))
            self._next_audio = self._next_audio + _AUDIO_FRAME & 0xFFFFFFFF

    def _add_audio(self, pkt: AudioPacket) -> None:
        if self._gop:
            self._gop.append(pkt)
        for subscriber in list(self._subscribers):
            if not subscriber.waiting_for_keyframe:
                subscriber.offer([pkt])

    def _inspect(self, pkt: VideoPacket) -> bool:
        """Record parameter sets and IDR data; tell whether the packet carries IDR data."""
        payload = pkt.payload
        kind = payload[0] & 0x1F
        if kind == NAL_FU_A:
            if len(payload) < 3 or payload[1] & 0x1F != NAL_IDR:
                return False
            if payload[1] & 0x80:
                header = payload[0] & 0xE0 | NAL_IDR
                self._idr = (self._idr or bytearray()) + _START_CODE + bytes([header])
            if self._idr is None:
                return False
            self._idr += payload[2:]
            has_idr = True
        else:
            has_idr = False
            for nal in split_stap(payload) if kind == NAL_STAP_A else (payload,):
                nal_type = nal[0] & 0x1F
                if nal_type == NAL_SPS and len(nal) >= 4:
                    self._sps = nal
                elif nal_type == NAL_PPS:
                    self._pps = nal
                elif nal_type == NAL_IDR:
                    self._idr = (self._idr or bytearray()) + _START_CODE + nal
                    has_idr = True
        if pkt.marker and self._idr is not None:
            if self.parameter_sets is not None:
                parameters = b"".join(_START_CODE + nal for nal in self.parameter_sets)
                self._keyframe = parameters + bytes(self._idr)
            self._idr = None
        return has_idr

    def _parameter_packet(self, timestamp: int) -> VideoPacket:
        nals = b"".join(len(nal).to_bytes(2, "big") + nal for nal in self.parameter_sets)
        return VideoPacket(bytes([0x60 | NAL_STAP_A]) + nals, timestamp, False)


class _ClientReader(asyncio.StreamReader):
    """Stream reader that signals the end of the connection while data is unread."""

    def __init__(self) -> None:
        super().__init__()
        self.closed = asyncio.Event()

    def feed_eof(self) -> None:
        self.closed.set()
        super().feed_eof()

    def set_exception(self, exc: Exception) -> None:
        self.closed.set()
        super().set_exception(exc)


class _Request:
    def __init__(self, method: str, url: str, headers: dict[str, str]) -> None:
        self.method = method
        self.url = url
        self.headers = headers


class _Track:
    """RTP state of one track of a client."""

    def __init__(self, track_id: int, channels: tuple[int, int]) -> None:
        self.channels = channels
        self.ssrc = secrets.randbits(32)
        self.sequence = secrets.randbits(16)
        self.start = secrets.randbits(31)
        self._payload_type = _PAYLOAD_TYPES[track_id]
        self._clock = _AUDIO_CLOCK if track_id == _AUDIO else _VIDEO_CLOCK
        self._packets = 0
        self._octets = 0

    def rtp_time(self, position: int) -> int:
        """RTP timestamp of a position, in 90 kHz ticks since the start of playback."""
        return self.start + position * self._clock // _VIDEO_CLOCK & 0xFFFFFFFF

    def packet(self, payload: bytes, position: int, marker: bool) -> bytes:
        """Build the interleaved RTP packet."""
        header = struct.pack(
            ">BBHII",
            0x80,
            marker << 7 | self._payload_type,
            self.sequence,
            self.rtp_time(position),
            self.ssrc,
        )
        self.sequence = self.sequence + 1 & 0xFFFF
        self._packets += 1
        self._octets += len(payload)
        return _interleave(self.channels[0], header + payload)

    def report(self, position: int, wall_time: float) -> bytes:
        """Build the RTCP packet that ties a position to the wall clock."""
        seconds = int(wall_time)
        report = struct.pack(
            ">BBHIIIIII",
            0x80,
            200,
            6,
            self.ssrc,
            seconds + _NTP_EPOCH & 0xFFFFFFFF,
            int((wall_time - seconds) * 2**32),
            self.rtp_time(position),
            self._packets & 0xFFFFFFFF,
            self._octets & 0xFFFFFFFF,
        )
        # All tracks of a client share one CNAME.
        chunk = struct.pack(">IBB", self.ssrc, 1, len(_CNAME)) + _CNAME
        chunk += bytes(4 - len(chunk) % 4)
        description = struct.pack(">BBH", 0x81, 202, len(chunk) // 4) + chunk
        return _interleave(self.channels[1], report + description)


def _interleave(channel: int, data: bytes) -> bytes:
    return struct.pack(">cBH", b"$", channel, len(data)) + data


class _Connection:
    """One RTSP client."""

    def __init__(
        self,
        server: RtspServer,
        reader: _ClientReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        self._server = server
        self._hub = server.hub
        self._reader = reader
        self._writer = writer
        self._session = secrets.token_hex(8)
        self._tracks: dict[int, _Track] = {}
        self._start: int | None = None  # timestamp of the first packet to play
        self._player: asyncio.Task | None = None

    async def run(self) -> None:
        try:
            while (request := await self._read_request()) is not None:
                if not await self._handle(request):
                    break
        except (OSError, EOFError, ValueError, TimeoutError, asyncio.LimitOverrunError) as err:
            _LOGGER.debug("RTSP connection closed: %r", err)
        except asyncio.CancelledError:
            self._writer.transport.abort()
            raise
        finally:
            if self._player is not None:
                self._player.cancel()
            self._writer.close()

    async def _read_request(self) -> _Request | None:
        while True:
            # A playing client may stay silent for as long as the stream lasts.
            timeout = None if self._player is not None else _REQUEST_TIMEOUT
            first = await asyncio.wait_for(self._reader.readexactly(1), timeout)
            if first == b"$":
                header = await self._reader.readexactly(3)
                await self._reader.readexactly(int.from_bytes(header[1:], "big"))
            elif first not in b"\r\n":
                break
        head = first + await asyncio.wait_for(
            self._reader.readuntil(b"\r\n\r\n"), _REQUEST_TIMEOUT
        )
        lines = head.decode("utf-8", "replace").split("\r\n")
        parts = lines[0].split()
        if len(parts) != 3 or not parts[2].startswith("RTSP/"):
            raise ValueError("not an RTSP request")
        headers = {}
        for line in lines[1:]:
            name, colon, value = line.partition(":")
            if colon:
                headers[name.strip().lower()] = value.strip()
        length = int(headers.get("content-length", 0))
        if not 0 <= length <= _MAX_BODY:
            raise ValueError("invalid body length")
        await asyncio.wait_for(self._reader.readexactly(length), _REQUEST_TIMEOUT)
        return _Request(parts[0].upper(), parts[1], headers)

    async def _handle(self, request: _Request) -> bool:
        """Answer a request; return False when the connection is to be closed."""
        method = request.method
        if method == "OPTIONS":
            await self._respond(request, 200, {"Public": _METHODS})
        elif method not in _METHODS.split(", "):
            await self._respond(request, 501)
        elif not self._server.serves(request.url):
            await self._respond(request, 404)
        elif method == "DESCRIBE":
            await self._describe(request)
        elif method == "SETUP":
            await self._setup(request)
        elif method == "GET_PARAMETER":
            await self._respond(request, 200)
        elif request.headers.get("session", "").split(";")[0].strip() != self._session:
            await self._respond(request, 454)
        elif method == "PLAY":
            await self._play(request)
        else:
            if self._player is not None:
                self._player.cancel()
            await self._respond(request, 200)
            return False
        return True

    async def _describe(self, request: _Request) -> None:
        with self._hub.viewer():
            expected = self._hub.is_live or self._server.request_stream()
            ready = expected and await self._unless_closed(
                self._hub.wait_ready(self._server.describe_timeout)
            )
            has_audio = (
                ready
                and self._server.audio
                and await self._unless_closed(self._hub.wait_audio(_AUDIO_TIMEOUT))
            )
        parameters = self._hub.parameter_sets
        if not ready or parameters is None:
            await self._respond(request, 503)
            return
        sps, pps = parameters
        sprop = ",".join(base64.b64encode(nal).decode() for nal in (sps, pps))
        fmtp = (
            "a=fmtp:96 packetization-mode=1;"
            f"profile-level-id={sps[1:4].hex().upper()};sprop-parameter-sets={sprop}"
        )
        body = "\r\n".join(
            (
                "v=0",
                "o=- 0 0 IN IP4 0.0.0.0",
                "s=Aiwit",
                "c=IN IP4 0.0.0.0",
                "t=0 0",
                "a=control:*",
                "m=video 0 RTP/AVP 96",
                f"a=rtpmap:96 H264/{_VIDEO_CLOCK}",
                fmtp,
                f"a=control:trackID={_VIDEO}",
                *(_AUDIO_SDP if has_audio else ()),
                "",
            )
        ).encode()
        headers = {
            "Content-Base": request.url.rstrip("/") + "/",
            "Content-Type": "application/sdp",
        }
        await self._respond(request, 200, headers, body)

    async def _unless_closed(self, condition: Coroutine[None, None, bool]) -> bool:
        """Wait for a condition of the stream as long as the client stays."""
        ready = asyncio.create_task(condition)
        closed = asyncio.create_task(self._reader.closed.wait())
        try:
            await asyncio.wait((ready, closed), return_when=asyncio.FIRST_COMPLETED)
            if not ready.done():
                raise ConnectionResetError("client left while waiting for the stream")
            return ready.result()
        finally:
            ready.cancel()
            closed.cancel()

    async def _setup(self, request: _Request) -> None:
        if self._player is not None:
            await self._respond(request, 455)
            return
        track_id = self._server.track_id(request.url) or _VIDEO
        channels = _interleaved_channels(
            request.headers.get("transport", ""), default=2 * track_id
        )
        taken = {
            channel
            for other, track in self._tracks.items()
            if other != track_id
            for channel in track.channels
        }
        if channels is None or taken.intersection(channels):
            await self._respond(request, 461)
            return
        track = self._tracks[track_id] = _Track(track_id, channels)
        transport = (
            f"RTP/AVP/TCP;unicast;interleaved={channels[0]}-{channels[1]};ssrc={track.ssrc:08X}"
        )
        await self._respond(
            request, 200, {"Transport": transport, "Session": f"{self._session};timeout=60"}
        )

    async def _play(self, request: _Request) -> None:
        if not self._tracks:
            await self._respond(request, 455)
            return
        headers = {"Session": self._session}
        if self._player is not None:
            await self._respond(request, 200, headers)
            return
        subscription = self._hub.subscribe()
        start = subscription.next_timestamp
        if start is not None:
            self._start_at(start)
        url = request.url.rstrip("/")
        headers["RTP-Info"] = ",".join(
            f"url={url}/trackID={track_id};seq={track.sequence}"
            + ("" if start is None else f";rtptime={track.rtp_time(0)}")
            for track_id, track in sorted(self._tracks.items())
        )
        await self._respond(request, 200, headers)
        self._player = asyncio.create_task(self._stream(subscription))

    def _start_at(self, timestamp: int) -> None:
        self._start = timestamp
        if _VIDEO in self._tracks:
            self._tracks[_VIDEO].start = timestamp

    async def _stream(self, subscription: _Subscription) -> None:
        with self._hub.viewer():
            await self._send_packets(subscription)

    async def _send_packets(self, subscription: _Subscription) -> None:
        try:
            async for data in self._packetize(subscription):
                self._writer.write(data)
                await asyncio.wait_for(self._writer.drain(), _WRITE_TIMEOUT)
        except (OSError, TimeoutError) as err:
            _LOGGER.debug("RTSP client dropped: %r", err)
            self._writer.transport.abort()
        else:
            self._writer.close()

    async def _packetize(self, subscription: _Subscription) -> AsyncIterator[bytes]:
        """Turn the stream into interleaved packets of the tracks that the client has set up."""
        wall_time = None
        position = next_report = 0
        last = self._start
        async for packet in subscription:
            if wall_time is None:
                wall_time = time.time()
            if last is None:
                self._start_at(packet.timestamp)
                last = packet.timestamp
            position += _ticks_between(last, packet.timestamp)
            last = packet.timestamp
            is_audio = isinstance(packet, AudioPacket)
            track = self._tracks.get(_AUDIO if is_audio else _VIDEO)
            # Sound from before the first picture has no place in the stream.
            if track is None or position < 0:
                continue
            if len(self._tracks) > 1 and position >= next_report:
                next_report = position + _REPORT_INTERVAL
                for reported in self._tracks.values():
                    yield reported.report(position, wall_time + position / _VIDEO_CLOCK)
            if is_audio:
                # One access unit: the length of the headers in bits, its size and index 0.
                header = struct.pack(">HH", 16, len(packet.payload) << 3)
                yield track.packet(header + packet.payload, position, True)
            else:
                yield track.packet(packet.payload, position, packet.marker)

    async def _respond(
        self,
        request: _Request,
        status: int,
        headers: dict[str, str] | None = None,
        body: bytes = b"",
    ) -> None:
        lines = [f"RTSP/1.0 {status} {_REASONS[status]}"]
        lines.append(f"CSeq: {request.headers.get('cseq', '0')}")
        lines.extend(f"{name}: {value}" for name, value in (headers or {}).items())
        if body:
            lines.append(f"Content-Length: {len(body)}")
        self._writer.write("\r\n".join(lines).encode() + b"\r\n\r\n" + body)
        await asyncio.wait_for(self._writer.drain(), _WRITE_TIMEOUT)


def _interleaved_channels(transport: str, default: int) -> tuple[int, int] | None:
    """Pick the interleaved channels from a Transport header, None if TCP is not offered."""
    for offer in transport.split(","):
        protocol, *parameters = (part.strip() for part in offer.split(";"))
        if protocol.upper() != "RTP/AVP/TCP":
            continue
        for parameter in parameters:
            name, _, value = parameter.partition("=")
            if name.lower() != "interleaved":
                continue
            first, _, second = value.partition("-")
            if not first.isdecimal() or (second and not second.isdecimal()):
                return None
            channels = int(first), int(second) if second else int(first) + 1
            return channels if max(channels) <= 255 else None
        return default, default + 1
    return None


class RtspServer:
    """Serves the hub's stream as RTP over the RTSP connection."""

    def __init__(
        self,
        hub: VideoHub,
        *,
        host: str = "127.0.0.1",
        port: int = 8654,
        path: str = "/aiwit",
        on_demand: Callable[[], bool | None] | None = None,
        describe_timeout: float = _DESCRIBE_TIMEOUT,
        audio: bool = False,
    ) -> None:
        self.hub = hub
        self.describe_timeout = describe_timeout
        self.audio = audio
        self._on_demand = on_demand
        self._host = host
        self._port = port
        self._path = "/" + path.strip("/")
        self._server: asyncio.Server | None = None
        self._clients: dict[asyncio.Task, asyncio.StreamWriter] = {}

    @property
    def port(self) -> int:
        """Bound port."""
        if self._server is None or not self._server.sockets:
            return self._port
        return self._server.sockets[0].getsockname()[1]

    def request_stream(self) -> bool:
        """Ask the owner to start the stream; only an answer of False is a refusal."""
        if self._on_demand is None:
            return True
        try:
            return self._on_demand() is not False
        except Exception:
            _LOGGER.exception("Failed to request the stream")
            return True

    def serves(self, url: str) -> bool:
        path = urlsplit(url).path.rstrip("/")
        return path == self._path or self.track_id(url) is not None

    def track_id(self, url: str) -> int | None:
        """Return the track that a URL names."""
        path = urlsplit(url).path.rstrip("/")
        for track_id in (_VIDEO, _AUDIO) if self.audio else (_VIDEO,):
            if path == f"{self._path}/trackID={track_id}":
                return track_id
        return None

    async def start(self) -> None:
        self._server = await asyncio.get_running_loop().create_server(
            lambda: asyncio.StreamReaderProtocol(_ClientReader(), self._accept),
            self._host,
            self._port,
        )

    async def stop(self) -> None:
        server, self._server = self._server, None
        if server is None:
            return
        server.close()
        clients = dict(self._clients)
        for task, writer in clients.items():
            task.cancel()
            writer.transport.abort()
        await asyncio.gather(*clients, return_exceptions=True)
        await server.wait_closed()

    def _accept(self, reader: _ClientReader, writer: asyncio.StreamWriter) -> None:
        peer = writer.get_extra_info("peername")
        if (
            not peer
            or not is_local_client(peer[0])
            or len(self._clients) >= _MAX_CLIENTS
        ):
            writer.transport.abort()
            return
        task = asyncio.create_task(self._serve(reader, writer))
        self._clients[task] = writer
        task.add_done_callback(self._clients.pop)

    async def _serve(self, reader: _ClientReader, writer: asyncio.StreamWriter) -> None:
        """Run a connection until its socket is closed."""
        await _Connection(self, reader, writer).run()
        with contextlib.suppress(OSError, TimeoutError):
            await asyncio.wait_for(writer.wait_closed(), _WRITE_TIMEOUT)
        writer.transport.abort()
