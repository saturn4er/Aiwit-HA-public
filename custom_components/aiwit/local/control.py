"""Local stand-in for the vendor cloud: device_check, command channel, keepalive, stun."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import string
import struct
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from email.utils import formatdate
from typing import Any

from .clients import ClientLimit
from .dns import is_local_client
from .oss import OSS_INFO, OSS_PK, STORAGE_BUCKET, STORAGE_ENDPOINT

_LOGGER = logging.getLogger(__name__)

MSG_ANNOUNCE = 131001
MSG_REGISTER = 131073
MSG_SLEEP = 131081
MSG_STATUS = 131087
MSG_KEEPALIVE = 131088
MSG_SESSION = 131090
MSG_PROPERTY = 131092
MSG_VIEWER = 131093
MSG_FORMAT = 131097
MSG_SLEEP_REPORT = 131100
MSG_WAKE = 132000

_DEFAULT_RING_VOLUME = 55
_DEFAULT_MOTION_LEVEL = 1

# The vendor cloud asks for status about every 8 s while a session is open.
_STATUS_INTERVAL = 8.0
_FIRST_STATUS_SN = 2
_IDLE_TIMEOUT = 60.0
_WAKE_TIMEOUT = 60.0
_VISITS = ("RING", "PIR")
# Several keepalive periods of about 16 s.
_PEER_SILENCE = 60.0
# A camera that is silent for this long is out of reach; a weak Wi-Fi loses a few keepalives.
_CAMERA_SILENCE = 180.0
# Pauses before each datagram of a wake burst. The first ones are lost on a camera that
# is just falling asleep, the late ones reach it.
_WAKE_PAUSES = (0.0, 0.0, 0.0, 0.1, 0.2, 0.5, 3.0, 2.0, 3.0, 5.2)
_HTTP_TIMEOUT = 30.0
_DRAIN_TIMEOUT = 10.0
_READ_SIZE = 4096
# The camera's messages take from 70 to about 700 bytes.
_MAX_BATCH = 64
_MAX_MESSAGE = 16 * 1024
_HTTP_LIMIT = 64 * 1024
_MAX_HTTP_BODY = 1024 * 1024

_MAX_CONNECTIONS = 32
_MAX_PER_HOST = 8
# A UID becomes part of identifiers and of the device page.
_UID = re.compile(r"[A-Za-z0-9_-]{8,64}")

_VIEWER_ID = "hasslocal"
_STUN_MAGIC = b"\x80\x62\x00\x00"
_STUN_HEADER = 12

# The .invalid TLD never resolves (RFC 6761), so the camera uploads nothing.
_NO_STORAGE = {
    "bucket": "local",
    "endpoint": "http://oss-eu-west-1.aliyuncs.com.invalid",
}
_STORAGE = {"bucket": STORAGE_BUCKET, "endpoint": f"http://{STORAGE_ENDPOINT}"}
# Documentation prefix (RFC 3849): the camera expects an IPv6 address next to the IPv4 one.
_NO_IPV6 = "2001:db8::1"


_KEY_CHARACTERS = string.ascii_letters + string.digits


def media_key(uid: str) -> str:
    """Return the key that the camera has to encrypt its video and audio with.

    The camera takes any 16 letters and digits with every session.
    """
    digest = hashlib.sha256(uid.encode()).digest()
    return "".join(_KEY_CHARACTERS[byte % len(_KEY_CHARACTERS)] for byte in digest[:16])


@dataclass(frozen=True)
class ServerConfig:
    """Addresses and ports handed to the camera."""

    advertise_ip: str
    http_port: int = 8100
    cmd_port: int = 8888
    udp_port: int = 25050
    p2p_port: int = 17051
    # Receives logins and answers none, as the vendor's stun server does.
    stun_port: int = 17052
    p2p_enc_port: int = 37051
    video_port: int = 34038
    audio_port: int = 33423
    speak_port: int = 39037


@dataclass(frozen=True)
class CameraHello:
    """Registration of a camera that has just woken up."""

    uid: str
    wakeup_type: str | None
    firmware: str | None
    mac: str | None
    remote_ip: str
    raw: dict = field(repr=False)


@dataclass(frozen=True)
class _Keepalive:
    """Latest keepalive of the sleeping camera: where and with what to wake it."""

    addr: tuple
    uid: str
    rand: int


class JsonSplitter:
    """Cuts a byte stream into JSON objects.

    Objects may be split across reads, and may follow each other with or without a
    newline. A newline inside an object marks it as broken and drops it. An object longer
    than `_MAX_MESSAGE` raises LimitOverrunError.
    """

    def __init__(self) -> None:
        self._reset()

    def _reset(self) -> None:
        self._buffer = bytearray()
        self._depth = 0
        self._in_string = False
        self._escaped = False

    def feed(self, data: bytes) -> list[dict]:
        messages = []
        for byte in data:
            if self._depth == 0 and byte != 0x7B:
                continue
            self._buffer.append(byte)
            if len(self._buffer) > _MAX_MESSAGE:
                raise asyncio.LimitOverrunError("message too long", len(self._buffer))
            if byte == 0x0A:
                self._reset()
            elif self._in_string:
                if self._escaped:
                    self._escaped = False
                elif byte == 0x5C:
                    self._escaped = True
                elif byte == 0x22:
                    self._in_string = False
            elif byte == 0x22:
                self._in_string = True
            elif byte == 0x7B:
                self._depth += 1
            elif byte == 0x7D:
                self._depth -= 1
                if self._depth == 0:
                    message = _loads(bytes(self._buffer))
                    self._reset()
                    if message is not None:
                        messages.append(message)
        return messages


def _loads(data: bytes) -> dict | None:
    try:
        message = json.loads(data)
    except (ValueError, RecursionError):
        return None
    return message if isinstance(message, dict) else None


def _dumps(message: dict) -> bytes:
    return json.dumps(message, separators=(",", ":")).encode()


def _text(value: Any) -> str | None:
    return None if value is None or value == "" else str(value)


async def _drain(writer: asyncio.StreamWriter) -> None:
    async with asyncio.timeout(_DRAIN_TIMEOUT):
        await writer.drain()


def _server_time() -> str:
    """Wall clock in UTC+8, the zone the camera converts from."""
    return time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(time.time() + 8 * 3600))


def device_config(config: ServerConfig, uploads: bool) -> dict:
    """Build the device_check response, which the camera applies from its next session.

    With `uploads` the camera gets the storage that it uploads the pictures of its events
    to. The tested firmware crashes with any other storage host that resolves.
    """
    ip = config.advertise_ip
    oss = _STORAGE if uploads else _NO_STORAGE
    return {
        "resultCode": 0,
        "msg": "",
        "content": {
            "cmd_servers": [
                {
                    "ip": ip,
                    "port": config.cmd_port,
                    "ssl_port": 8890,
                    "tls_port": 8891,
                    "udp_port": config.udp_port,
                }
            ],
            "current_time": int(time.time()),
            "enable_encryption": 0,
            "enable_encryption2": 1,
            "enable_tls_encryption": 1,
            "heartbeat_protocol": "tcp",
            "heartbeat_xor_encryption": 1,
            "is_test": 0,
            "iso_code": "ua",
            "local_time": time.strftime("%Y-%m-%d %H:%M:%S"),
            "oss_setting": {**oss, "ossFromId": 1},
            "oss_setting_v2": {**oss, "ossFromId": 9},
            "p2p_encrypt_servers": [
                {"ip": ip, "ipv6": _NO_IPV6, "port": config.p2p_enc_port}
            ],
            "p2p_servers": [{"ip": ip, "ipv6": _NO_IPV6, "port": config.p2p_port}],
            "push_servers": [f"http://{ip}:58720"],
            "push_servers_https": [f"https://{ip}"],
            "reverse_proxy_servers": [
                {"cmd_port": 9007, "ip": ip, "stream_port": 9008}
            ],
            "sleep_interval": 15,
            "stun_servers": [{"ip": ip, "port": config.stun_port}],
            "tcp_servers": [
                {"ip": ip, "port": 9007, "ssl_port": 9207, "xor_port": 9307}
            ],
            "tcp_sleep_interval": 60,
            "tcp_xor_servers": [{"ip": ip, "port": 9307}],
            "udp_servers": [{"ip": ip, "port": config.udp_port}],
        },
    }


def _session_message(
    config: ServerConfig, pk: str, ring_volume: int, motion_level: int, streams: bool
) -> dict:
    """Build the answer to a registration.

    Without `streams` the ports are 0 and the key is empty, as in the sessions that the
    vendor cloud opens for a command.
    """
    ip = config.advertise_ip
    return {
        "audio_port": config.audio_port if streams else 0,
        "ip": ip,
        "oss_info": OSS_INFO,
        "oss_pk": OSS_PK,
        "pk": pk if streams else "",
        "properties": [
            {"category": category, "value": value}
            for category, value in (
                ("sd_size", -1),
                ("sd_free_size", -1),
                ("wifi", -60),
                ("PIR", motion_level << 8),
                ("battery_level", 600),
                ("dateline", int(time.time())),
                ("ring_volume", ring_volume),
                ("last_charging_num", 0),
                ("last_charging_time", 0),
            )
        ],
        "speak_port": config.speak_port if streams else 0,
        "time": _server_time(),
        "video_port": config.video_port if streams else 0,
        "web_domain": [
            {"host": "http://api.gdxp.com", "ip": ip},
            {"host": "https://api.v2.gdxp.com", "ip": ip},
        ],
        "what": MSG_SESSION,
    }


def _stun_packet(message: dict, seq: int) -> bytes:
    body = _dumps(message)
    return _STUN_MAGIC + struct.pack("<2I", seq, _STUN_HEADER + len(body)) + body


def _login_handshake(config: ServerConfig, uid: str, port: int) -> list[bytes]:
    ip, video = config.advertise_ip, config.video_port
    messages = (
        {"cmd": "login", "err_no": 0, "ip": ip, "port": port, "rflag": 1, "uuid": uid},
        {
            "cmd": "trash",
            "encryptEnable": 0,
            "endPort": 0,
            "externalIp": ip,
            "externalPort": video,
            "ip": ip,
            "localIp": ip,
            "localPort": video,
        },
        {"cmd": "state", "jpeer": uid, "rflag": 0, "state": 1, "udid": _VIEWER_ID},
        {"cmd": "state", "err_no": 0, "rflag": 1},
        {"cmd": "ack", "udid": _VIEWER_ID, "peer": uid, "rflag": 0},
        {"cmd": "can-send", "rflag": 0, "type": "udp", "udid": _VIEWER_ID},
        {"cmd": "can-schedule", "peer": uid, "rflag": 0, "udid": _VIEWER_ID},
    )
    return [_stun_packet(message, seq) for seq, message in enumerate(messages)]


class _UdpProtocol(asyncio.DatagramProtocol):
    def __init__(self, answer: Callable[[bytes, tuple], list[bytes]]) -> None:
        self._answer = answer
        self._transport: asyncio.DatagramTransport | None = None
        self._closed = asyncio.Event()

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self._transport = transport  # type: ignore[assignment]

    def connection_lost(self, exc: Exception | None) -> None:
        self._closed.set()

    def send(self, data: bytes, addr: tuple) -> None:
        self._transport.sendto(data, addr)

    async def close(self) -> None:
        """Close the socket and wait until its port is free."""
        self._transport.close()
        await self._closed.wait()

    def datagram_received(self, data: bytes, addr: tuple) -> None:
        if not is_local_client(addr[0]):
            return
        try:
            for packet in self._answer(data, addr):
                self._transport.sendto(packet, addr)
        except Exception:
            _LOGGER.exception("Failed to answer a datagram from %s", addr[0])


class ControlServer:
    """Serves one camera; a second UID is logged and ignored.

    The camera is the one with `expected_uid`, or without it the first one to register
    that `can_pair` accepts. Any other UID gets no reply.
    Only private, loopback and link-local clients are served.

    Keepalives and stun packets count only from the address of the camera's latest
    registration. Keepalives from another address are accepted before the first
    registration, and while the camera has no connection and its registered address has
    been silent for `_PEER_SILENCE`. A registration is accepted from any address.

    `on_properties` gets `properties` of 131093 and 131100 and `info` of 131087.
    `on_card_formatted` gets the whole answer to `format_card`.
    `on_key` gets the media key of a session before the camera does.
    `on_disconnect` fires when the camera's latest registered connection ends.
    """

    def __init__(
        self,
        config: ServerConfig,
        *,
        on_hello: Callable[[CameraHello], None],
        on_properties: Callable[[str, dict], None],
        on_disconnect: Callable[[str], None],
        on_property_set: Callable[[str, dict, bool], None] = lambda uid, props, ok: None,
        on_card_formatted: Callable[[str, dict], None] = lambda uid, answer: None,
        on_key: Callable[[bytes], None] = lambda pk: None,
        expected_uid: str | None = None,
        can_pair: Callable[[str], bool] = lambda uid: True,
        host: str = "0.0.0.0",
        status_interval: float = _STATUS_INTERVAL,
        wake_timeout: float = _WAKE_TIMEOUT,
    ) -> None:
        self._config = config
        self._on_hello = on_hello
        self._on_properties = on_properties
        self._on_disconnect = on_disconnect
        self._on_property_set = on_property_set
        self._on_card_formatted = on_card_formatted
        self._on_key = on_key
        # Told to the camera when it registers.
        self.ring_volume = _DEFAULT_RING_VOLUME
        self.motion_level = _DEFAULT_MOTION_LEVEL
        # Whether the camera is told to upload the pictures of its events.
        self.uploads = False
        # Whether a camera that registers is told where to send its video and sound.
        # A ring or motion always is.
        self.streams = True
        self._host = host
        self._status_interval = status_interval
        self._wake_timeout = wake_timeout
        self._uid = expected_uid
        self._can_pair = can_pair
        self._live: asyncio.StreamWriter | None = None
        self._sleep_sent = False
        self._peer_ip: str | None = None
        self._peer_seen = 0.0
        self._last_heard: float | None = None
        self._bootstrap_tried = False
        self._bootstrapping = False
        self._announced = False
        self._keepalive: _Keepalive | None = None
        self._keepalive_listener: _UdpProtocol | None = None
        self._wake_expiry: asyncio.TimerHandle | None = None
        self._wake_burst: asyncio.Task | None = None
        self._servers: list[asyncio.Server] = []
        self._listeners: list[_UdpProtocol] = []
        self._clients = ClientLimit(_MAX_CONNECTIONS, _MAX_PER_HOST)

    async def start(self) -> None:
        """Bind every port. Raises OSError, with nothing left open, if one is taken."""
        config = self._config
        # A known camera is left asleep; its keepalives tell where to wake it.
        self._bootstrap_tried = self._uid is not None
        self._peer_ip = self._keepalive = self._last_heard = None
        try:
            for handler, port in (
                (self._serve_http, config.http_port),
                (self._serve_cmd, config.cmd_port),
            ):
                self._servers.append(
                    await asyncio.start_server(
                        self._tracked(handler), self._host, port, limit=_HTTP_LIMIT
                    )
                )
            self._keepalive_listener = await self._listen_udp(
                config.udp_port, self._answer_keepalive
            )
            for port in (config.p2p_port, config.p2p_enc_port):
                await self._listen_udp(
                    port,
                    lambda data, addr, port=port: self._answer_stun(data, addr, port),
                )
            await self._listen_udp(config.stun_port, lambda data, addr: [])
        except BaseException:
            await self.stop()
            raise

    async def stop(self) -> None:
        """Send the camera to sleep, close the listeners and the live connections."""
        self._disarm_wake()
        self.end_session()
        for listener in self._listeners:
            await listener.close()
        self._listeners.clear()
        for server in self._servers:
            server.close()
        self._servers.clear()
        await self._clients.cancel()

    @property
    def connected(self) -> bool:
        """Whether a registered camera holds a command connection."""
        return self._live is not None

    @property
    def is_awake(self) -> bool:
        """Whether the camera is connected and has not been sent to sleep."""
        return self._live is not None and not self._sleep_sent

    @property
    def is_waking(self) -> bool:
        """Whether the camera is being woken."""
        return self._wake_expiry is not None

    @property
    def is_camera_heard(self) -> bool:
        """Whether the camera is connected or has sent a keepalive lately."""
        return self._live is not None or (
            self._last_heard is not None
            and time.monotonic() - self._last_heard <= _CAMERA_SILENCE
        )

    def request_wake(self) -> None:
        """Wake the camera, retrying on its keepalives until it is awake or time is up.

        A registration proves that the camera is awake, and so does a message on the live
        connection unless the camera is on its way to sleep.
        """
        self._arm_wake()

    def cancel_wake(self) -> None:
        """Stop waking the camera."""
        self._disarm_wake()

    def set_property(self, category: str, value: int) -> None:
        """Ask the connected camera for a new value; on_property_set gets its answer."""
        if self._live is None:
            raise ConnectionError("The camera is not connected")
        message = {
            "properties": [{"category": category, "value": value}],
            "uid": self._uid,
            "what": MSG_PROPERTY,
        }
        self._live.write(_dumps(message) + b"\n")

    def format_card(self) -> None:
        """Erase the SD card of the awake camera; on_card_formatted gets its answer."""
        if not self.is_awake:
            raise ConnectionError("The camera is not awake")
        self._live.write(_dumps({"uid": _VIEWER_ID, "what": MSG_FORMAT}) + b"\n")

    def end_session(self) -> None:
        """Send the camera to sleep. Does nothing without a live connection."""
        if self._live is None:
            return
        self._sleep_sent = True
        self._live.write(_dumps({"what": MSG_SLEEP}) + b"\n")

    async def _listen_udp(
        self, port: int, answer: Callable[[bytes, tuple], list[bytes]]
    ) -> _UdpProtocol:
        _, listener = await asyncio.get_running_loop().create_datagram_endpoint(
            lambda: _UdpProtocol(answer), local_addr=(self._host, port)
        )
        self._listeners.append(listener)
        return listener

    def _tracked(self, handler):
        async def run(
            reader: asyncio.StreamReader, writer: asyncio.StreamWriter
        ) -> None:
            if not self._clients.admit(writer):
                writer.close()
                return
            try:
                await handler(reader, writer)
            except (OSError, EOFError, asyncio.LimitOverrunError) as err:
                _LOGGER.debug("Connection of a camera dropped: %r", err)
                writer.transport.abort()
            except Exception:
                _LOGGER.exception("Camera connection failed")
            finally:
                self._clients.release()
                writer.close()

        return run

    def _notify(self, callback: Callable, *args: Any) -> None:
        try:
            callback(*args)
        except Exception:
            _LOGGER.exception("Camera event callback failed")

    def _accepts(self, uid: Any) -> bool:
        if not isinstance(uid, str) or _UID.fullmatch(uid) is None:
            return False
        return self._can_pair(uid) if self._uid is None else uid == self._uid

    # device_check

    async def _serve_http(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        while True:
            async with asyncio.timeout(_HTTP_TIMEOUT):
                head = await reader.readuntil(b"\r\n\r\n")
                request, *lines = head.decode("latin-1").split("\r\n")
                headers = {
                    name.strip().lower(): value.strip()
                    for name, _, value in (line.partition(":") for line in lines)
                }
                length = headers.get("content-length", "0")
                if (
                    not (length.isascii() and length.isdecimal())
                    or len(length) > 9
                    or int(length) > _MAX_HTTP_BODY
                ):
                    return
                remaining = int(length)
                while remaining:
                    chunk = await reader.read(min(remaining, _HTTP_LIMIT))
                    if not chunk:
                        return
                    remaining -= len(chunk)
            parts = request.split(" ")
            if len(parts) != 3:
                return
            extra: dict[str, str] = {}
            if parts[1].startswith("/device_check/"):
                uid = parts[1].removeprefix("/device_check/").partition("?")[0]
                if not self._accepts(uid):
                    return
                body = _dumps(device_config(self._config, self.uploads))
                extra = {
                    "Date": formatdate(usegmt=True),
                    "Servertime": str(int(time.time())),
                }
            else:
                body = _dumps({"resultCode": 0, "msg": "", "content": {}})
            keep = headers.get("connection", "").lower() != "close"
            writer.write(
                (
                    "HTTP/1.1 200 OK\r\n"
                    "Content-Type: application/json;charset=utf-8\r\n"
                    f"Content-Length: {len(body)}\r\n"
                    f"Connection: {'keep-alive' if keep else 'close'}\r\n"
                    + "".join(f"{name}: {value}\r\n" for name, value in extra.items())
                    + "\r\n"
                ).encode()
                + body
            )
            await _drain(writer)
            if not keep:
                return

    # command channel

    async def _serve_cmd(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        splitter = JsonSplitter()
        hello: CameraHello | None = None
        poll: asyncio.Task | None = None
        try:
            while True:
                async with asyncio.timeout(_IDLE_TIMEOUT):
                    data = await reader.read(_READ_SIZE)
                if not data:
                    return
                messages = splitter.feed(data)
                if len(messages) > _MAX_BATCH:
                    raise asyncio.LimitOverrunError("too many messages", len(data))
                for message in messages:
                    if hello is not None:
                        self._on_camera_message(hello.uid, message, writer)
                        continue
                    if message.get("what") != MSG_REGISTER:
                        continue
                    hello = self._register(message, writer)
                    if hello is None:
                        return
                    poll = asyncio.create_task(self._poll_status(writer))
                    self._notify(self._on_hello, hello)
                await _drain(writer)
                # Neither read() nor drain() yields while data is buffered.
                await asyncio.sleep(0)
        finally:
            if poll is not None:
                poll.cancel()
            if hello is not None and self._live is writer:
                self._live = None
                self._peer_seen = self._last_heard = time.monotonic()
                self._notify(self._on_disconnect, hello.uid)

    def _register(
        self, message: dict, writer: asyncio.StreamWriter
    ) -> CameraHello | None:
        uid = message.get("uid")
        if not self._accepts(uid):
            _LOGGER.warning(
                "Ignoring the registration of an unexpected camera: %.12r", str(uid)[-8:]
            )
            return None
        self._uid = uid
        pk = media_key(uid)
        self._notify(self._on_key, pk.encode())
        self._peer_ip = writer.get_extra_info("peername")[0]
        self._sleep_sent = False
        self._disarm_wake()
        previous, self._live = self._live, writer
        if previous is not None:
            previous.close()
        wakeup_type = _text(message.get("wakeup_type"))
        streams = self.streams or (wakeup_type or "").upper() in _VISITS
        for reply in (
            _session_message(
                self._config, pk, self.ring_volume, self.motion_level, streams
            ),
            {"peer": uid, "uid": uid, "what": MSG_VIEWER},
            self._status_request(_FIRST_STATUS_SN),
        ):
            writer.write(_dumps(reply) + b"\n")
        return CameraHello(
            uid=uid,
            wakeup_type=wakeup_type,
            firmware=_text(message.get("firmware")),
            mac=_text(message.get("mac")),
            remote_ip=self._peer_ip,
            raw=message,
        )

    def _status_request(self, sn: int) -> dict:
        return {"sn": sn, "username": "", "what": MSG_STATUS}

    async def _poll_status(self, writer: asyncio.StreamWriter) -> None:
        sn = _FIRST_STATUS_SN
        while True:
            await asyncio.sleep(self._status_interval)
            if self._sleep_sent or self._live is not writer:
                return
            sn += 1
            writer.write(_dumps(self._status_request(sn)) + b"\n")

    def _on_camera_message(
        self, uid: str, message: dict, writer: asyncio.StreamWriter
    ) -> None:
        what = message.get("what")
        if self._live is writer and not self._sleep_sent and what != MSG_SLEEP_REPORT:
            self._disarm_wake()
        values: Any = None
        if what == MSG_VIEWER:
            values = message.get("properties")
        elif what == MSG_STATUS:
            values = message.get("info")
        elif what == MSG_SLEEP_REPORT:
            writer.write(
                _dumps({"err_no": 0, "uid": uid, "what": MSG_SLEEP_REPORT}) + b"\n"
            )
            content = message.get("content")
            values = content.get("properties") if isinstance(content, dict) else None
        elif what == MSG_PROPERTY and isinstance(message.get("properties"), list):
            changed = {
                item["category"]: item.get("value")
                for item in message["properties"]
                if isinstance(item, dict) and isinstance(item.get("category"), str)
            }
            self._notify(self._on_property_set, uid, changed, message.get("ret") == 0)
        elif what == MSG_FORMAT:
            self._notify(self._on_card_formatted, uid, message)
        else:
            _LOGGER.debug("The camera sent an unknown message %.20r", what)
        if isinstance(values, dict):
            # `username` lists the account e-mails.
            values = {k: v for k, v in values.items() if k != "username"}
            if values:
                self._notify(self._on_properties, uid, values)

    # keepalive and wake

    def _is_camera_address(self, ip: str) -> bool:
        if self._peer_ip is None:
            return True
        if ip == self._peer_ip:
            self._peer_seen = time.monotonic()
            return True
        return (
            self._live is None and time.monotonic() - self._peer_seen > _PEER_SILENCE
        )

    def _answer_keepalive(self, data: bytes, addr: tuple) -> list[bytes]:
        message = _loads(data)
        if message is None or not self._accepts(message.get("uid")):
            return []
        if not self._is_camera_address(addr[0]):
            return []
        if message.get("what") == MSG_ANNOUNCE:
            self._announced = True
        if message.get("what") != MSG_KEEPALIVE:
            return []
        self._last_heard = time.monotonic()
        rand = message.get("rand")
        self._keepalive = _Keepalive(
            addr, message["uid"], rand if type(rand) is int else 0
        )
        if self._peer_ip is None and not self._bootstrap_tried:
            self._bootstrap_tried = self._bootstrapping = True
            self._arm_wake()
        elif self._wake_expiry is not None:
            if self._wake_burst is not None and not self._wake_burst.done():
                return [data, self._wake_message(1)]
            self._start_burst()
        return [data]

    def _arm_wake(self) -> None:
        if self._wake_expiry is not None:
            self._wake_expiry.cancel()
        else:
            self._announced = False
        self._wake_expiry = asyncio.get_running_loop().call_later(
            self._wake_timeout, self._on_wake_expired
        )
        if self._keepalive is not None and self._live is None:
            self._start_burst()

    def _disarm_wake(self) -> None:
        self._bootstrapping = False
        if self._wake_expiry is not None:
            self._wake_expiry.cancel()
            self._wake_expiry = None
        if self._wake_burst is not None:
            self._wake_burst.cancel()
            self._wake_burst = None

    def _on_wake_expired(self) -> None:
        if self._bootstrapping:
            _LOGGER.warning(
                "The camera reaches our UDP port %d but not our command port %d: it %s",
                self._config.udp_port,
                self._config.cmd_port,
                "woke up but did not register with us"
                if self._announced
                else "did not react to the wake-up",
            )
        else:
            _LOGGER.debug("The camera did not register after a wake-up request")
        self._disarm_wake()

    def _start_burst(self) -> None:
        if self._wake_burst is None or self._wake_burst.done():
            self._wake_burst = asyncio.create_task(self._send_burst())

    async def _send_burst(self) -> None:
        for count, pause in enumerate(_WAKE_PAUSES, 1):
            if pause:
                await asyncio.sleep(pause)
            self._keepalive_listener.send(
                self._wake_message(count), self._keepalive.addr
            )

    def _wake_message(self, count: int) -> bytes:
        """Build a wake datagram: JSON followed by its number in the burst."""
        message = {
            "what": MSG_WAKE,
            "uid": self._keepalive.uid,
            "rand": self._keepalive.rand,
        }
        return _dumps(message) + str(count).encode()

    # stun

    def _answer_stun(self, data: bytes, addr: tuple, port: int) -> list[bytes]:
        # The camera registers before it logs in here.
        if addr[0] != self._peer_ip or data[:2] != _STUN_MAGIC[:2]:
            return []
        message = _loads(data[_STUN_HEADER:])
        if message is None or not self._accepts(message.get("udid")):
            return []
        if message.get("cmd") == "login":
            return _login_handshake(self._config, message["udid"], port)
        if message.get("cmd") == "heartbeat":
            return [_stun_packet({"cmd": "heartbeat", "err_no": 0, "rflag": 1}, 0)]
        return []
