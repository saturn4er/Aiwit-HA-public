#!/usr/bin/env python3
"""Emulate an Aiwit / EKEN battery doorbell on the network, to test the full-local mode.

The emulator resolves the control host of the camera through the DNS server under test,
asks that host for `device_check` and takes every other address and port from the answers.
It then sleeps, sending UDP keepalives, until it gets a wake datagram or its button is
pressed. Awake, it registers on the command port. Only after a wake
datagram or a restart it streams H.264 over KCP; in a session opened by its button or by
motion it sends no media and reports to the control host at the end. It keeps the
addresses it has stored until it is restarted.

    python3 tools/fake_camera.py --dns 192.0.2.10 --video clock.h264

The control port drives it while it runs:

    curl localhost:8099/ring      press the button
    curl localhost:8099/pir       trigger the motion sensor
    curl localhost:8099/restart   restart: ask for the addresses again, then register
    curl localhost:8099/status    state and counters as JSON

Without `--video`, ffmpeg generates a test picture with a running counter of seconds.
Without `--audio` the sound is silence.
Needs Python 3.11+ and the `cryptography` package.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import random
import socket
import struct
import subprocess
import sys
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

LOG = logging.getLogger("fake_camera")

ANNOUNCE, REGISTER, SLEEP, STATUS = 131001, 131073, 131081, 131087
PROPERTY, FORMAT = 131092, 131097
KEEPALIVE, SESSION, VIEWER, SLEEP_REPORT, WAKE = 131088, 131090, 131093, 131100, 132000

KCP = struct.Struct("<IBBHIIII")  # conv, cmd, frg, wnd, ts, sn, una, len
KCP_CONV = 0x444D04FE
KCP_PUSH, KCP_ACK = 81, 82
KCP_WINDOW = 64
KCP_TICK = 0.01
KCP_RTO, KCP_MAX_RTO = 0.2, 2.0
KCP_CLOCK_START = 8000
MAX_BACKLOG = 256

MEDIA_CLOCK_START = 6236
MAX_PAYLOAD = 1392
VIDEO_MARK, AUDIO_MARK = 0xE0, 0xE1
AUDIO_INTERVAL = 0.128
SILENCE = bytes.fromhex("fff16c40017ffc01182007")  # AAC-LC, 8 kHz, mono, ADTS

STUN_MAGIC = b"\x80\x62\x00\x00"
NAL_IDR, NAL_SPS, NAL_PPS = 5, 7, 8

VISITS = ("RING", "PIR")

CONNECT_TIMEOUT = 5.0
REPLY_TIMEOUT = 10.0
FALLING_ASLEEP = 1.0


@dataclass
class Settings:
    dns: str
    dns_port: int = 53
    host: str = "api.gdxp.com"
    http_port: int = 8100
    uid: str = "EKDB_00000000-0000-0000-0000-000000000000"
    mac: str = "020000000001"
    fps: float = 15.0
    loss: float = 0.02
    keepalive: float = 16.0
    wake_delay: float = 3.0
    battery: int = 87
    rssi: int = -58
    format_seconds: float = 19.0
    format_error: int = 0
    stale_cmd: tuple[str, int] | None = None
    seed: int | None = None


@dataclass
class Stats:
    state: str = "off"
    wakes: list[str] = field(default_factory=list)
    keepalives: int = 0
    sessions: int = 0
    stale_dials: int = 0
    missed_accepts: int = 0
    frames: int = 0
    dropped_frames: int = 0
    segments: int = 0
    retransmits: int = 0
    acked: int = 0
    speak_replies: int = 0
    session_seconds: list[float] = field(default_factory=list)
    cmd_address: str = ""
    udp_address: str = ""


# Video source


@dataclass(frozen=True)
class Frame:
    nals: tuple[bytes, ...]
    keyframe: bool


def read_frames(data: bytes) -> list[Frame]:
    """Split an Annex-B stream with one slice per picture into frames."""
    frames: list[Frame] = []
    parameters: list[bytes] = []
    for chunk in data.split(b"\x00\x00\x01")[1:]:
        nal = chunk.rstrip(b"\x00")
        kind = nal[0] & 0x1F if nal else 0
        if kind in (NAL_SPS, NAL_PPS):
            parameters.append(nal)
        elif kind in (1, NAL_IDR):
            frames.append(Frame((*parameters, nal), kind == NAL_IDR))
            parameters = []
    while frames and not frames[0].keyframe:
        frames.pop(0)
    if not frames or len(frames[0].nals) < 3:
        raise ValueError("the video must contain SPS, PPS and an IDR picture")
    return frames


def read_sounds(data: bytes) -> list[bytes]:
    """Split an ADTS stream into frames."""
    sounds = []
    while data:
        size = int.from_bytes(data[3:6], "big") >> 5 & 0x1FFF
        if data[:4] != SILENCE[:4] or not 7 < size <= len(data):
            raise ValueError("the audio must be ADTS with AAC-LC, 8 kHz, mono")
        sounds.append(data[:size])
        data = data[size:]
    return sounds


def generate_video(path: Path, fps: float, seconds: int = 300) -> None:
    """Encode a test picture with a running counter of seconds."""
    subprocess.run(
        [
            *("ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi"),
            *("-i", f"testsrc=size=960x544:rate={fps:g}:duration={seconds}"),
            *("-c:v", "libx264", "-preset", "veryfast", "-profile:v", "baseline"),
            *("-pix_fmt", "yuv420p", "-b:v", "600k", "-g", str(round(fps * 2))),
            *("-x264-params", "slices=1:sliced-threads=0:scenecut=0"),
            *("-f", "h264", str(path)),
        ],
        check=True,
    )


def payloads(frame: Frame) -> list[bytes]:
    """Packetize a frame as RTP H.264: STAP-A for parameter sets, FU-A for long slices."""
    *parameters, nal = frame.nals
    result = []
    if parameters:
        result.append(
            b"\x78" + b"".join(len(p).to_bytes(2, "big") + p for p in parameters)
        )
    if len(nal) <= MAX_PAYLOAD:
        return [*result, nal]
    size = MAX_PAYLOAD - 2
    chunks = [nal[pos : pos + size] for pos in range(1, len(nal), size)]
    for index, chunk in enumerate(chunks):
        start, end = index == 0, index == len(chunks) - 1
        header = start << 7 | end << 6 | nal[0] & 0x1F
        result.append(bytes((nal[0] & 0x60 | 28, header)) + chunk)
    return result


class RecordEncoder:
    """Wraps payloads in the RTP-like records of the camera, encrypted with the pk."""

    def __init__(self, pk: str, mark: int) -> None:
        key = pk.encode("ascii")
        self._cipher = Cipher(algorithms.AES(key), modes.CBC(key))
        self._mark = mark
        self._seq = 0

    def encode(self, timestamp_ms: int, payload: bytes) -> bytes:
        encryptor = self._cipher.encryptor()
        padded = payload + bytes(-len(payload) % 16)
        header = struct.pack(
            ">BBHI", 0x80, self._mark, self._seq & 0xFFFF, timestamp_ms & 0xFFFFFFFF
        )
        self._seq += 1
        return (
            header
            + struct.pack("<I", len(payload))
            + encryptor.update(padded)
            + encryptor.finalize()
        )


# Transport


@dataclass
class _Segment:
    body: bytes
    due: float = 0.0
    rto: float = KCP_RTO
    sent: int = 0


class KcpSender(asyncio.DatagramProtocol):
    """Sending half of a KCP connection; stalls when 64 segments are unacknowledged."""

    def __init__(self, stats: Stats, loss: float, rng: random.Random) -> None:
        self._stats = stats
        self._loss = loss
        self._rng = rng
        self._queue: deque[bytes] = deque()
        self._flight: dict[int, _Segment] = {}
        self._next = 0
        self._una = 0
        self._started = time.monotonic()
        self._transport: asyncio.DatagramTransport | None = None

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self._transport = transport  # type: ignore[assignment]

    def error_received(self, exc: Exception) -> None:
        LOG.debug("media socket error: %s", exc)

    @property
    def backlog(self) -> int:
        return len(self._queue)

    def push(self, body: bytes) -> None:
        self._queue.append(body)

    def datagram_received(self, data: bytes, addr: tuple) -> None:
        if self._rng.random() < self._loss:
            return
        for pos in range(0, len(data) - KCP.size + 1, KCP.size):
            conv, cmd, _, _, _, sn, una, _ = KCP.unpack_from(data, pos)
            if conv != KCP_CONV or cmd != KCP_ACK:
                continue
            for number in [n for n in self._flight if n == sn or n < una]:
                del self._flight[number]
                self._stats.acked += 1
        self._una = min(self._flight, default=self._next)

    async def run(self) -> None:
        while True:
            self._flush(time.monotonic())
            await asyncio.sleep(KCP_TICK)

    def _flush(self, now: float) -> None:
        while self._queue and self._next < self._una + KCP_WINDOW:
            self._flight[self._next] = _Segment(self._queue.popleft())
            self._next += 1
        if not self._flight:
            self._una = self._next
        clock = KCP_CLOCK_START + int((now - self._started) * 1000)
        for sn, segment in self._flight.items():
            if now < segment.due:
                continue
            if segment.sent:
                self._stats.retransmits += 1
                segment.rto = min(segment.rto * 1.5, KCP_MAX_RTO)
            else:
                self._stats.segments += 1
            segment.sent += 1
            segment.due = now + segment.rto
            if self._rng.random() >= self._loss:
                header = KCP.pack(
                    *(KCP_CONV, KCP_PUSH, 0, KCP_WINDOW, clock, sn, 0),
                    len(segment.body),
                )
                self._transport.sendto(header + segment.body)


class Datagrams(asyncio.DatagramProtocol):
    """Connected UDP socket with a receive queue."""

    def __init__(self) -> None:
        self._received: asyncio.Queue[bytes] = asyncio.Queue()
        self._transport: asyncio.DatagramTransport | None = None

    @classmethod
    async def open(cls, address: tuple[str, int]) -> Datagrams:
        _, protocol = await asyncio.get_running_loop().create_datagram_endpoint(
            cls, remote_addr=address
        )
        return protocol

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self._transport = transport  # type: ignore[assignment]

    def datagram_received(self, data: bytes, addr: tuple) -> None:
        self._received.put_nowait(data)

    def error_received(self, exc: Exception) -> None:
        LOG.debug("socket error: %s", exc)

    def send(self, data: bytes) -> None:
        self._transport.sendto(data)

    async def recv(self, timeout: float | None = None) -> bytes:
        return await asyncio.wait_for(self._received.get(), timeout)

    def close(self) -> None:
        self._transport.close()


def dumps(message: dict) -> bytes:
    return json.dumps(message, separators=(",", ":")).encode()


async def resolve(host: str, server: tuple[str, int]) -> str:
    """Ask one DNS server for the IPv4 address of a name."""
    query_id = random.getrandbits(16).to_bytes(2, "big")
    labels = b"".join(bytes([len(p)]) + p.encode() for p in host.split("."))
    question = labels + b"\x00\x00\x01\x00\x01"
    sock = await Datagrams.open(server)
    try:
        for _ in range(3):
            sock.send(query_id + b"\x01\x00\x00\x01\x00\x00\x00\x00\x00\x00" + question)
            try:
                reply = await sock.recv(2)
            except TimeoutError:
                continue
            pos = 12 + len(question)
            answers = int.from_bytes(reply[6:8], "big")
            while answers and reply[:2] == query_id:
                answers -= 1
                while reply[pos] and reply[pos] < 0xC0:
                    pos += 1 + reply[pos]
                pos += 2 if reply[pos] else 1
                kind, _, _, size = struct.unpack_from("!HHIH", reply, pos)
                pos += 10 + size
                if kind == 1:
                    return socket.inet_ntoa(reply[pos - 4 : pos])
            raise OSError(f"no address for {host}")
        raise TimeoutError(f"DNS server {server[0]} does not answer")
    finally:
        sock.close()


async def http_get(address: tuple[str, int], host: str, path: str) -> dict:
    async with asyncio.timeout(REPLY_TIMEOUT):
        reader, writer = await asyncio.open_connection(*address)
        try:
            writer.write(
                f"GET {path} HTTP/1.1\r\nHost: {host}:{address[1]}\r\n"
                "Connection: close\r\n\r\n".encode()
            )
            head, _, body = (await reader.read()).partition(b"\r\n\r\n")
        finally:
            writer.close()
    if b" 200 " not in head.split(b"\r\n")[0]:
        raise OSError(f"unexpected answer to {path}")
    return json.loads(body)


# Camera


class FakeCamera:
    """One doorbell that alternates between sleep and sessions."""

    def __init__(
        self,
        settings: Settings,
        frames: list[Frame],
        sounds: list[bytes] | None = None,
    ) -> None:
        self.ring_volume = 56
        self.motion_level = 1
        self.sd_free = 6658
        self.settings = settings
        self.stats = Stats()
        self._frames = frames
        self._sounds = sounds or [SILENCE]
        self._rng = random.Random(settings.seed)
        self._trigger: asyncio.Queue[str] = asyncio.Queue()
        self._udp: tuple[str, int] = ("", 0)
        self._stun: tuple[str, int] = ("", 0)
        self._cmd: tuple[str, int] = ("", 0)
        self._started = time.monotonic()

    def press(self, wakeup_type: str) -> None:
        """Wake the camera by its button ("RING"), motion ("PIR") or a restart ("OTHER")."""
        self._trigger.put_nowait(wakeup_type)

    async def run(self) -> None:
        await self._fetch_config()
        if self.settings.stale_cmd:
            self._cmd = self.settings.stale_cmd
        while True:
            wakeup_type = await self._sleep()
            self.stats.wakes.append(wakeup_type)
            LOG.info("woken up by %s", wakeup_type)
            self._set_state("waking")
            try:
                await self._session(wakeup_type)
            except (OSError, EOFError, TimeoutError, ValueError) as err:
                LOG.warning("session failed: %r", err)

    def _set_state(self, state: str) -> None:
        self.stats.state = state
        LOG.info("state: %s", state)

    async def _fetch_config(self) -> None:
        settings = self.settings
        while True:
            try:
                ip = await resolve(settings.host, (settings.dns, settings.dns_port))
                reply = await http_get(
                    (ip, settings.http_port),
                    settings.host,
                    f"/device_check/{settings.uid}",
                )
                break
            except (OSError, TimeoutError, ValueError) as err:
                LOG.warning("no configuration yet: %r", err)
                await asyncio.sleep(5)
        content = reply["content"]
        cmd, udp, stun = (
            content[key][0] for key in ("cmd_servers", "udp_servers", "stun_servers")
        )
        self._cmd = cmd["ip"], cmd["port"]
        self._udp = udp["ip"], udp["port"]
        self._stun = stun["ip"], stun["port"]
        self.stats.cmd_address = "%s:%d" % self._cmd
        self.stats.udp_address = "%s:%d" % self._udp
        LOG.info("configured: cmd %s:%d, udp %s:%d", *self._cmd, *self._udp)

    async def _sleep(self) -> str:
        """Send keepalives until something wakes the camera; return what did."""
        self._set_state("asleep")
        sock = await Datagrams.open(self._udp)
        deaf_until = time.monotonic() + FALLING_ASLEEP
        listener = asyncio.create_task(self._wait_for_wake(sock, deaf_until))
        button = asyncio.create_task(self._trigger.get())
        try:
            done, _ = await asyncio.wait(
                (listener, button), return_when=asyncio.FIRST_COMPLETED
            )
            return button.result() if button in done else "WIFI"
        finally:
            listener.cancel()
            button.cancel()
            sock.close()

    async def _wait_for_wake(self, sock: Datagrams, deaf_until: float) -> None:
        while True:
            rand = self._rng.randrange(10000)
            sock.send(
                dumps(
                    {
                        "what": KEEPALIVE,
                        "uid": self.settings.uid,
                        "k": "0" * 33,
                        "rand": rand,
                    }
                )
            )
            self.stats.keepalives += 1
            due = time.monotonic() + self.settings.keepalive
            while (left := due - time.monotonic()) > 0:
                try:
                    data = await sock.recv(left)
                except TimeoutError:
                    break
                try:
                    message, _ = json.JSONDecoder().raw_decode(data.decode())
                except ValueError:
                    continue
                if (
                    message.get("what") == WAKE
                    and message.get("uid") == self.settings.uid
                    and message.get("rand") == rand
                    and time.monotonic() >= deaf_until
                ):
                    return

    async def report_visit(self) -> None:
        """Tell the control host about a ring or motion that nobody answered."""
        settings = self.settings
        try:
            ip = await resolve(settings.host, (settings.dns, settings.dns_port))
            await http_get(
                (ip, settings.http_port),
                settings.host,
                f"/device_sdcard_missed_accept/{settings.uid}/1",
            )
            self.stats.missed_accepts += 1
        except (OSError, TimeoutError, ValueError) as err:
            LOG.warning("visit not reported: %r", err)

    async def _session(self, wakeup_type: str) -> None:
        await asyncio.sleep(self.settings.wake_delay)
        if wakeup_type == "OTHER":
            await self._fetch_config()
        address = self._cmd
        sock = await Datagrams.open(self._udp)
        sock.send(dumps({"what": ANNOUNCE, "uid": self.settings.uid, "sn": 0}))
        sock.close()
        if address == self.settings.stale_cmd:
            self.stats.stale_dials += 1
            LOG.info("dialing the stored cmd address %s:%d", *address)
        async with asyncio.timeout(CONNECT_TIMEOUT):
            reader, writer = await asyncio.open_connection(*address)
        started = time.monotonic()
        try:
            await _Session(self, reader, writer).run(wakeup_type)
        finally:
            writer.close()
            self.stats.session_seconds.append(round(time.monotonic() - started, 1))

    async def stream(self, session: dict) -> None:
        """Send audio and video and keep the speak and stun channels alive."""
        ip, pk = session["ip"], session["pk"]
        loop = asyncio.get_running_loop()
        transports = []
        senders = []
        try:
            for key in ("video_port", "audio_port"):
                transport, sender = await loop.create_datagram_endpoint(
                    lambda: KcpSender(self.stats, self.settings.loss, self._rng),
                    remote_addr=(ip, session[key]),
                )
                transports.append(transport)
                senders.append(sender)
            video, audio = senders
            async with asyncio.TaskGroup() as group:
                group.create_task(video.run())
                group.create_task(audio.run())
                group.create_task(self._send_video(video, pk))
                group.create_task(self._send_audio(audio, pk))
                group.create_task(self._speak((ip, session["speak_port"])))
                group.create_task(self._login_stun())
        finally:
            for transport in transports:
                transport.close()

    async def _send_video(self, sender: KcpSender, pk: str) -> None:
        encoder = RecordEncoder(pk, VIDEO_MARK)
        interval = 1 / self.settings.fps
        started = time.monotonic()
        index = int((started - self._started) / interval) % len(self._frames)
        while not self._frames[index].keyframe:
            index -= 1
        skipping = False
        count = 0
        while True:
            frame = self._frames[index]
            if sender.backlog > MAX_BACKLOG:
                skipping = True
            elif frame.keyframe:
                skipping = False
            if skipping:
                self.stats.dropped_frames += 1
            else:
                timestamp = MEDIA_CLOCK_START + round(count * interval * 1000)
                for payload in payloads(frame):
                    sender.push(encoder.encode(timestamp, payload))
                self.stats.frames += 1
            index = (index + 1) % len(self._frames)
            count += 1
            await asyncio.sleep(max(0, started + count * interval - time.monotonic()))

    async def _send_audio(self, sender: KcpSender, pk: str) -> None:
        encoder = RecordEncoder(pk, AUDIO_MARK)
        timestamp = MEDIA_CLOCK_START
        started = time.monotonic()
        count = 0
        while True:
            if sender.backlog < MAX_BACKLOG:
                sender.push(encoder.encode(timestamp, self._sounds[count % len(self._sounds)]))
            timestamp += round(AUDIO_INTERVAL * 1000)
            count += 1
            await asyncio.sleep(max(0, started + count * AUDIO_INTERVAL - time.monotonic()))

    async def _speak(self, address: tuple[str, int]) -> None:
        sock = await Datagrams.open(address)
        try:
            synced = False
            while True:
                command = "listener-heartbeat" if synced else "sync"
                sock.send(dumps({"cmd": command, "udid": self.settings.uid}))
                try:
                    reply = json.loads(await sock.recv(2))
                    if reply["cmd"] != command:
                        raise ValueError(f"unexpected reply {reply}")
                    self.stats.speak_replies += 1
                except TimeoutError:
                    LOG.warning("speak port does not answer %s", command)
                    continue
                if synced:
                    await asyncio.sleep(5)
                synced = True
        finally:
            sock.close()

    async def _login_stun(self) -> None:
        sock = await Datagrams.open(self._stun)
        try:
            command, seq = "login", 0
            while True:
                body = dumps(
                    {"cmd": command, "udid": self.settings.uid, "k": "", "rflag": 0}
                )
                sock.send(
                    STUN_MAGIC + struct.pack("<2I", seq, 12 + len(body)) + body
                )
                seq += 1
                try:
                    reply = json.loads((await sock.recv(2))[12:])
                    if reply["cmd"] == "login":
                        command = "heartbeat"
                except TimeoutError:
                    LOG.warning("stun port does not answer %s", command)
                await asyncio.sleep(10)
        finally:
            sock.close()


class _Session:
    """One command connection, from the registration to the sleep report."""

    def __init__(
        self,
        camera: FakeCamera,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        self._camera = camera
        self._settings = camera.settings
        self._reader = reader
        self._writer = writer

    def _send(self, message: dict) -> None:
        self._writer.write(dumps(message))

    async def _receive(self, timeout: float | None = None) -> dict:
        line = await asyncio.wait_for(self._reader.readline(), timeout)
        if not line.endswith(b"\n"):
            raise EOFError("command connection closed by the server")
        return json.loads(line)

    async def _expect(self, what: int) -> dict:
        async with asyncio.timeout(REPLY_TIMEOUT):
            while (message := await self._receive())["what"] != what:
                pass
        return message

    @property
    def _reported_motion_level(self) -> int:
        level = self._camera.motion_level
        return level and max(level, 3)

    def _apply(self, properties: list[dict]) -> None:
        for item in properties:
            if item["category"] == "ring_volume":
                self._camera.ring_volume = item["value"]
            elif item["category"] == "PIR":
                self._camera.motion_level = item["value"] >> 8

    def _properties(self) -> dict:
        return {
            "PIR": self._reported_motion_level,
            "ring_volume": self._camera.ring_volume,
            "firmware_ver": "3.5.5",
            "mcu_ver": "1.6.8",
            "rssi": self._settings.rssi,
            "ssid": "test",
        }

    async def run(self, wakeup_type: str) -> None:
        uid = self._settings.uid
        self._send(
            {
                "what": REGISTER,
                "mac": self._settings.mac,
                "uid": uid,
                "state": 1,
                "mode": 2,
                "category": "DBV5",
                "vendor": 1,
                "version": "v1",
                "firmware": 355,
                "poweron_reason": 128,
                "wakeup_type": wakeup_type,
                "k": "0" * 33,
            }
        )
        session = await self._expect(SESSION)
        self._apply(session["properties"])
        self._send({"what": SESSION, "uid": uid, "err_no": 0, "ret": 0})
        await self._expect(VIEWER)
        self._send(
            {"uid": uid, "what": VIEWER, "properties": self._properties(), "ret": 0}
        )
        self._camera.stats.sessions += 1
        self._camera._set_state("streaming")
        commands = asyncio.create_task(self._serve_commands())
        tasks = {commands}
        if wakeup_type not in VISITS and session["video_port"]:
            tasks.add(asyncio.create_task(self._camera.stream(session)))
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        if wakeup_type in VISITS:
            await self._camera.report_visit()
        self._camera._set_state("falling asleep")
        self._send(
            {
                "what": SLEEP_REPORT,
                "uid": uid,
                "content": {
                    "properties": {
                        **self._properties(),
                        "sd_size": 7385,
                        "sd_free_size": self._camera.sd_free,
                    },
                    "unread_event": int(wakeup_type in VISITS),
                },
            }
        )
        ack = await self._expect(SLEEP_REPORT)
        LOG.info("sleep report acknowledged: %s", ack)

    async def _format(self) -> None:
        await asyncio.sleep(self._settings.format_seconds)
        error = self._settings.format_error
        if not error:
            self._camera.sd_free = 7385
        self._send(
            {
                "what": FORMAT,
                "info": {"tf_volume": 7385, "tf_free_space": self._camera.sd_free},
                "uid": self._settings.uid,
                "err_no": error,
                "ret": error,
            }
        )

    async def _serve_commands(self) -> None:
        """Answer status requests until the server sends the camera to sleep."""
        while (message := await self._receive())["what"] != SLEEP:
            if message["what"] == PROPERTY:
                self._apply(message["properties"])
                self._send({**message, "ret": 0})
            elif message["what"] == FORMAT:
                await self._format()
            elif message["what"] == STATUS:
                self._send(
                    {
                        "sn": message["sn"],
                        "what": STATUS,
                        "uid": self._settings.uid,
                        "info": {
                            "battery_level": self._settings.battery,
                            "rssi": self._settings.rssi,
                            "username": ["user@example.test"],
                        },
                    }
                )


# Command line


async def serve_control(camera: FakeCamera, host: str, port: int) -> asyncio.Server:
    """Answer /ring, /pir, /restart and /status over HTTP."""
    actions: dict[str, Callable[[], None]] = {
        "/ring": lambda: camera.press("RING"),
        "/pir": lambda: camera.press("PIR"),
        "/restart": lambda: camera.press("OTHER"),
        "/status": lambda: None,
    }

    async def handle(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            request = (await reader.readuntil(b"\r\n\r\n")).split(b" ")
            action = actions.get(request[1].decode("latin-1"))
            if action:
                action()
            body = json.dumps(vars(camera.stats)).encode() + b"\n"
            status = b"200 OK" if action else b"404 Not Found"
            writer.write(
                b"HTTP/1.1 " + status + b"\r\nContent-Type: application/json\r\n"
                b"Content-Length: %d\r\nConnection: close\r\n\r\n" % len(body) + body
            )
            await writer.drain()
        except (OSError, EOFError, IndexError, asyncio.LimitOverrunError):
            pass
        finally:
            writer.close()

    return await asyncio.start_server(handle, host, port)


def parse_address(value: str) -> tuple[str, int]:
    host, _, port = value.rpartition(":")
    if not host or not port.isdecimal():
        raise argparse.ArgumentTypeError("expected HOST:PORT")
    return host, int(port)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    defaults = Settings(dns="")
    parser = argparse.ArgumentParser(description="Emulate an Aiwit / EKEN doorbell.")
    parser.add_argument("--dns", required=True, help="IP address of the DNS server")
    parser.add_argument("--dns-port", type=int, default=defaults.dns_port)
    parser.add_argument("--host", default=defaults.host, help="control host to resolve")
    parser.add_argument("--http-port", type=int, default=defaults.http_port)
    parser.add_argument("--uid", default=defaults.uid)
    parser.add_argument("--mac", default=defaults.mac)
    parser.add_argument("--video", type=Path, help="Annex-B H.264, one slice per picture")
    parser.add_argument("--audio", type=Path, help="ADTS file, AAC-LC, 8 kHz, mono")
    parser.add_argument("--fps", type=float, default=defaults.fps)
    parser.add_argument(
        "--loss", type=float, default=defaults.loss, help="share of lost datagrams"
    )
    parser.add_argument("--keepalive", type=float, default=defaults.keepalive)
    parser.add_argument(
        "--wake-delay", type=float, default=defaults.wake_delay, help="boot time in s"
    )
    parser.add_argument("--battery", type=int, default=defaults.battery)
    parser.add_argument("--rssi", type=int, default=defaults.rssi)
    parser.add_argument("--format-seconds", type=float, default=defaults.format_seconds)
    parser.add_argument(
        "--format-error", type=int, default=0, help="err_no of the answer to a format"
    )
    parser.add_argument(
        "--stale-cmd",
        type=parse_address,
        metavar="HOST:PORT",
        help="old cmd address, which the camera dials until it is restarted",
    )
    parser.add_argument("--seed", type=int, help="make losses reproducible")
    parser.add_argument("--control-host", default="127.0.0.1")
    parser.add_argument("--control-port", type=int, default=8099)
    parser.add_argument("--verbose", action="store_true")
    return parser.parse_args(argv)


async def amain(args: argparse.Namespace) -> None:
    video = args.video
    if video is None:
        video = Path("fake_camera.h264")
        if not video.exists():
            LOG.info("generating %s", video)
            generate_video(video, args.fps)
    settings = Settings(
        **{name: getattr(args, name) for name in Settings.__dataclass_fields__}
    )
    sounds = read_sounds(args.audio.read_bytes()) if args.audio else None
    camera = FakeCamera(settings, read_frames(video.read_bytes()), sounds)
    async with await serve_control(camera, args.control_host, args.control_port):
        await camera.run()


def main() -> int:
    args = parse_args()
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    try:
        asyncio.run(amain(args))
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
