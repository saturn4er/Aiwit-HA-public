"""Receiver for the camera's A/V datagrams.

The camera sends media over KCP: every datagram carries one or more segments with a
24-byte header, and a message is one RTP-like record whose body is AES-128-CBC
encrypted. The camera keeps at most 64 unacknowledged segments in flight, so every
received segment is acknowledged.
"""
from __future__ import annotations

import asyncio
import json
import logging
import struct
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from .dns import is_local_client

_LOGGER = logging.getLogger(__name__)

# conv, cmd, frg, wnd, ts, sn, una, len
_SEGMENT = struct.Struct("<IBBHIIII")
_CMD_PUSH, _CMD_ACK, _CMD_WASK, _CMD_WINS = 81, 82, 83, 84
_RECV_WINDOW = 256
_SEND_WINDOW = 64
_MAX_FRAGMENTS = 128
_GAP_TIMEOUT = 1.0
_CLOCK_RESET_MS = 1000

_RTP_HEADER = 12
_RTP_VIDEO_PT = 96
_RTP_AUDIO_PT = 97
# AMR, G.711, PCM and the like, as the vendor's app knows them.
_RTP_OTHER_AUDIO_PTS = frozenset({101, 102, 103, 105, 107})
_AES_BLOCK = 16
_ADTS_HEADER = 7

NAL_SLICE, NAL_IDR, NAL_SPS, NAL_PPS = 1, 5, 7, 8
NAL_STAP_A, NAL_FU_A = 24, 28

_CLOCK_KHZ = 90
_FRAME_MS = 67
_MIN_STEP = _CLOCK_KHZ
_MAX_STEP_MS = 10_000
_MAX_AUDIO_SKEW_MS = 3000
_MAX_UNIT_PACKETS = 2000
_PEER_IDLE = 3.0
_MAX_PEERS = 8


@dataclass(frozen=True)
class VideoPacket:
    """One decrypted RTP H.264 payload: a single NAL, a STAP-A or a FU-A."""

    payload: bytes
    timestamp: int  # 90 kHz, 32-bit
    marker: bool  # last packet of an access unit


@dataclass(frozen=True)
class AudioPacket:
    """One decrypted AAC-LC frame, 8 kHz mono, without its ADTS header."""

    payload: bytes
    timestamp: int  # 90 kHz, 32-bit, on the timeline of the video


def split_stap(payload: bytes) -> Iterator[bytes]:
    """Yield the NAL units aggregated in a STAP-A payload."""
    pos = 1
    while pos + 2 <= len(payload):
        size = int.from_bytes(payload[pos : pos + 2], "big")
        pos += 2
        if not size or pos + size > len(payload):
            return
        yield payload[pos : pos + size]
        pos += size


def starts_keyframe(payload: bytes) -> bool:
    """Tell whether decoding can start at this payload."""
    kind = payload[0] & 0x1F
    if kind == NAL_FU_A:
        return bool(payload[1] & 0x80) and payload[1] & 0x1F == NAL_IDR
    if kind == NAL_STAP_A:
        return any(nal[0] & 0x1F in (NAL_IDR, NAL_SPS) for nal in split_stap(payload))
    return kind in (NAL_IDR, NAL_SPS)


def ends_access_unit(payload: bytes) -> bool:
    """Tell whether this payload completes a slice; the camera codes one slice per picture."""
    kind = payload[0] & 0x1F
    if kind == NAL_FU_A:
        return bool(payload[1] & 0x40) and payload[1] & 0x1F in (NAL_SLICE, NAL_IDR)
    if kind == NAL_STAP_A:
        return any(nal[0] & 0x1F in (NAL_SLICE, NAL_IDR) for nal in split_stap(payload))
    return kind in (NAL_SLICE, NAL_IDR)


def _is_h264_payload(payload: bytes) -> bool:
    kind = payload[0] & 0x1F
    if payload[0] & 0x80:
        return False
    if kind == NAL_FU_A:
        return len(payload) > 2
    return 1 <= kind <= NAL_STAP_A


def _strip_adts(frame: bytes) -> bytes | None:
    """Return the AAC-LC data of an ADTS frame, None unless it is one block of 8 kHz mono."""
    if len(frame) <= _ADTS_HEADER:
        return None
    header = int.from_bytes(frame[:_ADTS_HEADER], "big")
    is_expected = (
        header >> 44 == 0xFFF
        and header >> 41 & 0b11 == 0  # layer
        and header >> 40 & 1  # no CRC
        and header >> 38 & 0b11 == 1  # AAC-LC
        and header >> 34 & 0b1111 == 11  # 8 kHz
        and header >> 30 & 0b111 == 1  # mono
        and header >> 13 & 0x1FFF == len(frame)
        and header & 0b11 == 0  # one block
    )
    return frame[_ADTS_HEADER:] if is_expected else None


class KcpReceiver:
    """Receiving half of a KCP connection with one peer."""

    def __init__(self) -> None:
        self.generation = 0
        self._reset(None)

    def _reset(self, conv: int | None) -> None:
        self._conv = conv
        self._next: int | None = None
        self._clock = 0
        self._first_window: dict[int, int] = {}
        self._pending: dict[int, tuple[int, bytes]] = {}
        self._gap_since: float | None = None
        self._fragments: list[bytes] = []
        self._lost = False

    def feed(self, data: bytes, now: float) -> tuple[bytes, list[tuple[bytes, bool]]]:
        """Process a datagram.

        Returns the reply to send back and the completed messages in order, each with a
        flag telling that data before it was lost.
        """
        acks: list[tuple[int, int]] = []
        messages: list[tuple[bytes, bool]] = []
        probed = False
        pos = 0
        while pos + _SEGMENT.size <= len(data):
            conv, cmd, frg, _wnd, ts, sn, _una, size = _SEGMENT.unpack_from(data, pos)
            pos += _SEGMENT.size
            if not _CMD_PUSH <= cmd <= _CMD_WINS or pos + size > len(data):
                break
            body = data[pos : pos + size]
            pos += size
            if cmd == _CMD_PUSH:
                if self._is_new_connection(conv, ts, sn, body):
                    self.generation += 1
                    self._reset(conv)
                    acks.clear()
                    messages.clear()
                if self._accept(sn, frg, body):
                    acks.append((ts, sn))
                self._clock = max(self._clock, ts)
                self._collect(now, messages)
            elif cmd == _CMD_WASK and conv == self._conv:
                probed = True
        return self._reply(acks, probed), messages

    def _is_new_connection(self, conv: int, ts: int, sn: int, body: bytes) -> bool:
        """Tell whether a segment belongs to a session that has restarted sn at 0.

        The first segments of the new session may be missing, so any sn of the first send
        window counts. A retransmission inside a session repeats the body of its segment,
        and its sn is at most a send window behind the expected one.
        """
        if self._next is None or conv != self._conv:
            return True
        if sn >= _SEND_WINDOW:
            return False
        if self._clock - ts > _CLOCK_RESET_MS:
            return True
        if ts > self._clock and sn < self._next - _SEND_WINDOW:
            return True
        return self._first_window.get(sn, hash(body)) != hash(body)

    def _accept(self, sn: int, frg: int, body: bytes) -> bool:
        if self._next is None:
            # A receiver that joins a running connection can only be missing segments
            # that are still in the sender's window.
            self._next = max(0, sn - _SEND_WINDOW + 1)
        if sn >= self._next + _RECV_WINDOW:
            return False
        if sn < _SEND_WINDOW:
            self._first_window[sn] = hash(body)
        if sn >= self._next:
            self._pending.setdefault(sn, (frg, body))
        return True

    def _collect(self, now: float, messages: list[tuple[bytes, bool]]) -> None:
        if self._pending and self._next not in self._pending:
            if self._gap_since is None:
                self._gap_since = now
            elif now - self._gap_since > _GAP_TIMEOUT:
                self._next = min(self._pending)
                self._fragments.clear()
                self._lost = True
        while (segment := self._pending.pop(self._next, None)) is not None:
            self._next += 1
            self._gap_since = None
            frg, body = segment
            self._fragments.append(body)
            if frg == 0:
                messages.append((b"".join(self._fragments), self._lost))
                self._fragments.clear()
                self._lost = False
            elif len(self._fragments) >= _MAX_FRAGMENTS:
                self._fragments.clear()
                self._lost = True

    def _reply(self, acks: list[tuple[int, int]], probed: bool) -> bytes:
        window = _RECV_WINDOW - len(self._pending)
        una = self._next or 0
        reply = [
            _SEGMENT.pack(self._conv, _CMD_ACK, 0, window, ts, sn, una, 0) for ts, sn in acks
        ]
        if probed:
            reply.append(_SEGMENT.pack(self._conv, _CMD_WINS, 0, window, 0, 0, una, 0))
        return b"".join(reply)


class RecordDecoder:
    """Extracts the plaintext payload from a media record."""

    def __init__(self, pk: bytes) -> None:
        if len(pk) != _AES_BLOCK:
            raise ValueError("pk must be 16 bytes")
        self._cipher = Cipher(algorithms.AES(pk), modes.CBC(pk))

    def decode(self, record: bytes) -> tuple[int, bytes] | None:
        """Return the millisecond timestamp and the H.264 payload of a valid video record."""
        decrypted = self._decrypt(record, _RTP_VIDEO_PT)
        if decrypted is None or not _is_h264_payload(decrypted[1]):
            return None
        return decrypted

    def decode_audio(self, record: bytes) -> tuple[int, bytes] | None:
        """Return the millisecond timestamp and the AAC data of a valid audio record."""
        decrypted = self._decrypt(record, _RTP_AUDIO_PT)
        if decrypted is None or (payload := _strip_adts(decrypted[1])) is None:
            return None
        return decrypted[0], payload

    def unknown_audio_type(self, record: bytes) -> int | None:
        """Return the payload type of a valid audio record in an unsupported format."""
        kind = record[1] & 0x7F if len(record) > 1 else None
        if kind != _RTP_AUDIO_PT and kind not in _RTP_OTHER_AUDIO_PTS:
            return None
        decrypted = self._decrypt(record, kind)
        if decrypted is None:
            return None
        if kind == _RTP_AUDIO_PT and _strip_adts(decrypted[1]) is not None:
            return None
        return kind

    def _decrypt(self, record: bytes, payload_type: int) -> tuple[int, bytes] | None:
        size = len(record) - _RTP_HEADER
        if size < _AES_BLOCK or size % _AES_BLOCK:
            return None
        if record[0] != 0x80 or record[1] & 0x7F != payload_type:
            return None
        timestamp = int.from_bytes(record[4:8], "big")
        length = int.from_bytes(record[8:12], "little")
        if not size - _AES_BLOCK < length <= size:
            return None
        decryptor = self._cipher.decryptor()
        plain = decryptor.update(record[_RTP_HEADER:]) + decryptor.finalize()
        if any(plain[length:]):
            return None
        return timestamp, plain[:length]


class UnknownAudioReport:
    """Names the unsupported audio format of one camera in the log, once."""

    def __init__(self) -> None:
        self._done = False

    def check(self, decoder: RecordDecoder, record: bytes) -> None:
        """Report the record if its format is unsupported; the key must have proven right."""
        if self._done or (kind := decoder.unknown_audio_type(record)) is None:
            return
        self._done = True
        _LOGGER.warning(
            "The sound of the camera has an unsupported format (payload type %d), so the live "
            "view is silent: only AAC-LC with 8 kHz in mono is known",
            kind,
        )


class VideoTimeline:
    """Turns decoded records of successive sessions into one continuous packet stream.

    Output starts at a keyframe and consists of complete access units with strictly
    increasing timestamps. The pause between two sessions is kept as a timestamp gap of
    the same length. Audio is placed on the timeline by the clock it shares with the video.
    """

    def __init__(self) -> None:
        self._anchor_ms: int | None = None
        self._anchor_out = 0
        self._last_ms = 0
        self._out = -_MIN_STEP
        self._arrival: float | None = None
        self._unit: list[bytes] = []
        self._synced = False
        self._audio_out = -1

    def restart(self) -> None:
        """Begin a new camera session."""
        self._anchor_ms = None
        self.resync()

    def resync(self) -> None:
        """Discard packets up to the next keyframe."""
        self._synced = False
        self._unit.clear()

    def push(self, timestamp_ms: int, payload: bytes, now: float) -> list[VideoPacket]:
        """Add a payload; return the packets of the access unit it completes."""
        if not -_CLOCK_RESET_MS <= timestamp_ms - self._last_ms <= _MAX_STEP_MS:
            self._anchor_ms = None
        self._last_ms = timestamp_ms
        if not self._synced:
            if not starts_keyframe(payload):
                return []
            self._synced = True
        self._unit.append(payload)
        if not ends_access_unit(payload):
            if len(self._unit) >= _MAX_UNIT_PACKETS:
                self.resync()
            return []
        unit, self._unit = self._unit, []
        self._out = max(self._out + _MIN_STEP, self._map(timestamp_ms, now))
        self._arrival = now
        timestamp = self._out & 0xFFFFFFFF
        return [
            VideoPacket(part, timestamp, index == len(unit)) for index, part in enumerate(unit, 1)
        ]

    def place_audio(self, timestamp_ms: int, payload: bytes) -> AudioPacket | None:
        """Return the packet of an audio frame, None if it is not part of the video's session.

        Audio and video arrive on separate connections, so around the start of a session a
        frame can belong to another session than the latest video.
        """
        if self._anchor_ms is None or timestamp_ms < self._anchor_ms:
            return None
        if abs(timestamp_ms - self._last_ms) > _MAX_AUDIO_SKEW_MS:
            return None
        out = self._anchor_out + (timestamp_ms - self._anchor_ms) * _CLOCK_KHZ
        if out <= self._audio_out:
            return None
        self._audio_out = out
        return AudioPacket(payload, out & 0xFFFFFFFF)

    def _map(self, timestamp_ms: int, now: float) -> int:
        if self._anchor_ms is None:
            pause_ms = _FRAME_MS
            if self._arrival is None:
                self._anchor_out = 0
            else:
                pause_ms = max(pause_ms, round((now - self._arrival) * 1000))
                self._anchor_out = self._out + pause_ms * _CLOCK_KHZ
            self._anchor_ms = timestamp_ms
        return self._anchor_out + (timestamp_ms - self._anchor_ms) * _CLOCK_KHZ


class _KcpProtocol(asyncio.DatagramProtocol):
    """Acknowledges everything a peer sends and hands complete messages over."""

    def __init__(
        self, on_message: Callable[[KcpReceiver, bytes, bool, float], None] | None = None
    ) -> None:
        self._on_message = on_message
        self._peers: dict[tuple, KcpReceiver] = {}
        self._transport: asyncio.DatagramTransport | None = None

    def connection_made(self, transport: asyncio.DatagramTransport) -> None:
        self._transport = transport

    def datagram_received(self, data: bytes, addr: tuple) -> None:
        if len(data) < _SEGMENT.size or not _CMD_PUSH <= data[4] <= _CMD_WINS:
            return
        receiver = self._peers.pop(addr, None)
        if receiver is None:
            if data[4] != _CMD_PUSH or not is_local_client(addr[0]):
                return
            while len(self._peers) >= _MAX_PEERS:
                del self._peers[next(iter(self._peers))]
            receiver = KcpReceiver()
        self._peers[addr] = receiver
        now = time.monotonic()
        reply, messages = receiver.feed(data, now)
        if reply and self._transport is not None:
            self._transport.sendto(reply, addr)
        if self._on_message is None:
            return
        for message, lost in messages:
            try:
                self._on_message(receiver, message, lost, now)
            except Exception:
                _LOGGER.exception("Failed to process a media record")

    def error_received(self, exc: OSError) -> None:
        _LOGGER.debug("Media socket error: %s", exc)


class _SpeakProtocol(_KcpProtocol):
    """Answers the JSON messages that the camera sends on the speak port."""

    def datagram_received(self, data: bytes, addr: tuple) -> None:
        if not data.startswith(b"{"):
            super().datagram_received(data, addr)
            return
        if not is_local_client(addr[0]):
            return
        try:
            command = json.loads(data).get("cmd")
        except (ValueError, RecursionError):
            return
        if command == "sync":
            port = self._transport.get_extra_info("sockname")[1]
            reply = {"cmd": "sync", "err_on": 0, "speak_port": port}
        elif command == "listener-heartbeat":
            reply = {
                "clients_cnt": 1,
                "cmd": "listener-heartbeat",
                "err_on": 0,
                "packet_loss": 0.0,
                # With 0 the camera stops sending media to this server.
                "relay_enable": 1,
                "video_recv_rate": 154.0,
            }
        else:
            return
        self._transport.sendto(json.dumps(reply, separators=(",", ":")).encode(), addr)


class MediaReceiver:
    """Binds the media ports and delivers decrypted video and audio packets."""

    def __init__(
        self,
        *,
        pk: bytes | None = None,
        on_video: Callable[[VideoPacket], None],
        on_audio: Callable[[AudioPacket], None] | None = None,
        host: str = "0.0.0.0",
        video_port: int = 34038,
        audio_port: int = 33423,
        speak_port: int = 39037,
    ) -> None:
        self._decoder = RecordDecoder(pk) if pk else None
        self._on_video = on_video
        self._on_audio = on_audio
        self._host = host
        self._ports = (video_port, audio_port, speak_port)
        self._transports: list[asyncio.DatagramTransport] = []
        self._timeline = VideoTimeline()
        self._retired: list[KcpReceiver] = []
        self._source: KcpReceiver | None = None
        self._generation = 0
        self._last_record = 0.0
        self._audio_source: tuple[KcpReceiver, int] | None = None
        self._old_audio_source: tuple[KcpReceiver, int] | None = None
        self._last_audio = 0.0
        self._last_restart = 0.0
        self._reported_invalid = False
        self._unknown_audio = UnknownAudioReport()

    def set_key(self, pk: bytes) -> None:
        """Decrypt the records of the session that starts with this key."""
        self._decoder = RecordDecoder(pk)
        self._reported_invalid = False

    async def start(self) -> None:
        loop = asyncio.get_running_loop()
        factories = (
            lambda: _KcpProtocol(self._handle_video),
            lambda: _KcpProtocol(self._handle_audio),
            _SpeakProtocol,
        )
        try:
            for port, factory in zip(self._ports, factories):
                transport, _ = await loop.create_datagram_endpoint(
                    factory, local_addr=(self._host, port)
                )
                self._transports.append(transport)
        except OSError:
            await self.stop()
            raise

    async def stop(self) -> None:
        transports, self._transports = self._transports, []
        for transport in transports:
            transport.close()
        await asyncio.sleep(0)

    @property
    def ports(self) -> tuple[int, ...]:
        """Bound video, audio and speak ports."""
        return tuple(t.get_extra_info("sockname")[1] for t in self._transports)

    def _handle_video(
        self, receiver: KcpReceiver, record: bytes, lost: bool, now: float
    ) -> None:
        decoded = self._decoder.decode(record) if self._decoder else None
        if decoded is None:
            if not self._reported_invalid:
                self._reported_invalid = True
                _LOGGER.warning(
                    "The video of the camera cannot be decrypted: it does not use the key of "
                    "this session. Restart the camera if the live view stays black"
                )
            if receiver is self._source:
                self._timeline.resync()
            return
        if not self._select(receiver, now):
            return
        self._last_record = now
        if lost:
            self._timeline.resync()
        for packet in self._timeline.push(*decoded, now):
            self._on_video(packet)

    def _handle_audio(
        self, receiver: KcpReceiver, record: bytes, _lost: bool, now: float
    ) -> None:
        if self._on_audio is None or self._decoder is None:
            return
        decoded = self._decoder.decode_audio(record)
        source = receiver, receiver.generation
        if (
            decoded
            and self._accepts_audio(source, now)
            and (packet := self._timeline.place_audio(*decoded))
        ):
            self._audio_source = source
            self._last_audio = now
            self._on_audio(packet)
        # Valid video proves that the key is right, so the record is no noise.
        if decoded is None and self._source is not None:
            self._unknown_audio.check(self._decoder, record)

    def _accepts_audio(self, source: tuple[KcpReceiver, int], now: float) -> bool:
        """Tell whether a connection can carry the sound of the current video session.

        The clock of every session starts near the same value, so a late frame of the
        previous session cannot be told by its timestamp.
        """
        if source == self._old_audio_source and now - self._last_restart < _PEER_IDLE:
            return False
        return self._audio_source in (None, source) or now - self._last_audio >= _PEER_IDLE

    def _select(self, receiver: KcpReceiver, now: float) -> bool:
        """Follow the most recent connection; a superseded one only takes over from silence."""
        if receiver is not self._source:
            if receiver in self._retired and now - self._last_record < _PEER_IDLE:
                return False
            retired = [peer for peer in self._retired if peer is not receiver]
            if self._source is not None:
                retired.append(self._source)
            self._retired = retired[-_MAX_PEERS:]
        elif receiver.generation == self._generation:
            return True
        self._source = receiver
        self._generation = receiver.generation
        if self._audio_source is not None:
            self._old_audio_source, self._audio_source = self._audio_source, None
        self._last_restart = now
        self._timeline.restart()
        return True
