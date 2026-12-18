"""Fan-out of the live video stream and an RTSP 1.0 server for it."""
from __future__ import annotations

import asyncio
import base64
import contextlib
import logging
import secrets
import struct
import time
from collections import deque
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import contextmanager
from urllib.parse import urlsplit
from weakref import WeakSet

from .media import (
    NAL_FU_A,
    NAL_IDR,
    NAL_PPS,
    NAL_SPS,
    NAL_STAP_A,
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
_REQUEST_TIMEOUT = 60.0
_WRITE_TIMEOUT = 10.0
_MAX_BODY = 64 * 1024
_PAYLOAD_TYPE = 96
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


class _Subscription:
    """Bounded packet queue of one consumer; ends when the camera goes silent."""

    def __init__(self, hub: VideoHub, backlog: list[VideoPacket]) -> None:
        self._hub = hub
        self._queue = deque(backlog)
        self._wakeup = asyncio.Event()
        self._created = time.monotonic()
        self.waiting_for_keyframe = not backlog

    def offer(self, packets: list[VideoPacket]) -> None:
        self._queue.extend(packets)
        span = (self._queue[-1].timestamp - self._queue[0].timestamp) & 0xFFFFFFFF
        if len(self._queue) > _MAX_QUEUE_PACKETS or (
            len(self._queue) > len(packets) and span > _MAX_QUEUE_TICKS
        ):
            self._queue.clear()
            self.waiting_for_keyframe = True
        self._wakeup.set()

    def __aiter__(self) -> _Subscription:
        return self

    async def __anext__(self) -> VideoPacket:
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
    """Keeps the parameter sets and the current GOP, and feeds subscribers."""

    def __init__(self, *, idle_timeout: float = _IDLE_TIMEOUT) -> None:
        self.idle_timeout = idle_timeout
        self.last_packet_at = float("-inf")
        self._sps: bytes | None = None
        self._pps: bytes | None = None
        self._gop: list[VideoPacket] = []
        self._gop_has_idr = False
        self._idr: bytearray | None = None
        self._last: VideoPacket | None = None
        self._keyframe: bytes | None = None
        self._subscribers: WeakSet[_Subscription] = WeakSet()
        self._ready = asyncio.Event()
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
        try:
            await asyncio.wait_for(self._ready.wait(), timeout)
        except TimeoutError:
            return False
        return True

    def subscribe(self) -> AsyncIterator[VideoPacket]:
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
            self._ready.set()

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
        self._channel: int | None = None
        self._ssrc = secrets.randbits(32)
        self._sequence = secrets.randbits(16)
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
            if not self._hub.is_live:
                self._server.request_stream()
            ready = await self._wait_for_stream()
        parameters = self._hub.parameter_sets
        if not ready or parameters is None:
            await self._respond(request, 503)
            return
        sps, pps = parameters
        sprop = ",".join(base64.b64encode(nal).decode() for nal in (sps, pps))
        fmtp = (
            f"a=fmtp:{_PAYLOAD_TYPE} packetization-mode=1;"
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
                f"m=video 0 RTP/AVP {_PAYLOAD_TYPE}",
                f"a=rtpmap:{_PAYLOAD_TYPE} H264/90000",
                fmtp,
                "a=control:trackID=0",
                "",
            )
        ).encode()
        headers = {
            "Content-Base": request.url.rstrip("/") + "/",
            "Content-Type": "application/sdp",
        }
        await self._respond(request, 200, headers, body)

    async def _wait_for_stream(self) -> bool:
        ready = asyncio.create_task(self._hub.wait_ready(self._server.describe_timeout))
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
        channels = _interleaved_channels(request.headers.get("transport", ""))
        if channels is None:
            await self._respond(request, 461)
            return
        self._channel = channels[0]
        transport = (
            f"RTP/AVP/TCP;unicast;interleaved={channels[0]}-{channels[1]};ssrc={self._ssrc:08X}"
        )
        await self._respond(
            request, 200, {"Transport": transport, "Session": f"{self._session};timeout=60"}
        )

    async def _play(self, request: _Request) -> None:
        if self._channel is None:
            await self._respond(request, 455)
            return
        headers = {"Session": self._session}
        if self._player is None:
            url = request.url.rstrip("/")
            headers["RTP-Info"] = f"url={url}/trackID=0;seq={self._sequence}"
        await self._respond(request, 200, headers)
        if self._player is None:
            self._player = asyncio.create_task(self._stream(self._channel))

    async def _stream(self, channel: int) -> None:
        with self._hub.viewer():
            await self._send_packets(channel)

    async def _send_packets(self, channel: int) -> None:
        try:
            async for packet in self._hub.subscribe():
                header = struct.pack(
                    ">cBHBBHII",
                    b"$",
                    channel,
                    12 + len(packet.payload),
                    0x80,
                    packet.marker << 7 | _PAYLOAD_TYPE,
                    self._sequence,
                    packet.timestamp,
                    self._ssrc,
                )
                self._sequence = self._sequence + 1 & 0xFFFF
                self._writer.write(header + packet.payload)
                await asyncio.wait_for(self._writer.drain(), _WRITE_TIMEOUT)
        except (OSError, TimeoutError) as err:
            _LOGGER.debug("RTSP client dropped: %r", err)
            self._writer.transport.abort()
        else:
            self._writer.close()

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


def _interleaved_channels(transport: str) -> tuple[int, int] | None:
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
        return 0, 1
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
        on_demand: Callable[[], None] | None = None,
        describe_timeout: float = _DESCRIBE_TIMEOUT,
    ) -> None:
        self.hub = hub
        self.describe_timeout = describe_timeout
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

    def request_stream(self) -> None:
        """Ask the owner to start the stream."""
        if self._on_demand is None:
            return
        try:
            self._on_demand()
        except Exception:
            _LOGGER.exception("Failed to request the stream")

    def serves(self, url: str) -> bool:
        path = urlsplit(url).path.rstrip("/")
        return path in (self._path, f"{self._path}/trackID=0")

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
        task = asyncio.create_task(self._serve(reader, writer))
        self._clients[task] = writer
        task.add_done_callback(self._clients.pop)

    async def _serve(self, reader: _ClientReader, writer: asyncio.StreamWriter) -> None:
        """Run a connection until its socket is closed."""
        await _Connection(self, reader, writer).run()
        with contextlib.suppress(OSError, TimeoutError):
            await asyncio.wait_for(writer.wait_closed(), _WRITE_TIMEOUT)
        writer.transport.abort()
