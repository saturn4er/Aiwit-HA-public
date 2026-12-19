#!/usr/bin/env python3
"""Report every session of the camera in a capture: video, uploads, crash or not.

    session_report.py live.pcap
    session_report.py live.pcap --json

One session goes from a wake-up to the next registration. The
verdict is CRASH if the camera restarts by itself (poweron_reason 16) or its crash counter
grows, CLEAN if it reported going to sleep, else OPEN. Decode errors need ffmpeg.
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# Appended: the integration's select.py must not shadow the stdlib module.
sys.path += [str(ROOT / "custom_components" / "aiwit"), str(ROOT / "tools")]

from camera_pcap import TCP, Packet, StreamCutter, read_packets  # noqa: E402
from local.control import JsonSplitter  # noqa: E402
from local.media import (  # noqa: E402
    NAL_FU_A,
    NAL_STAP_A,
    KcpReceiver,
    RecordDecoder,
    VideoTimeline,
    split_stap,
)

REGISTER, STATUS, SESSION, SLEEP_REPORT = 131073, 131087, 131090, 131100
CRASH_REASON = 16
CRASH_WAKEUP = "OTHER"
CMD_PORT = 8888
STUN_MAGIC = b"\x80\x62"
START_CODE = b"\0\0\0\1"


@dataclass
class Session:
    start: float
    wakeup_type: str
    poweron_reason: int | None
    fetched: bool = False
    uploads: int = 0
    stun: dict[str, int] = field(default_factory=dict)
    first_media: float | None = None
    last_media: float | None = None
    last_packet: float = 0.0
    frames: int = 0
    bad_records: int = 0
    decode_errors: int | None = None
    crashes_before: list[int] | None = None
    crashes_after: list[int] | None = None
    next_poweron_reason: int | None = None
    slept: bool = False
    video: bytes = field(default=b"", repr=False)

    @property
    def media_seconds(self) -> float:
        if self.first_media is None:
            return 0.0
        return self.last_media - self.first_media

    @property
    def new_crashes(self) -> int | None:
        """Crashes between the two counter readings.

        The counters are per day, today first, and move one place at midnight in UTC+8.
        """
        before, after = self.crashes_before, self.crashes_after
        if not before or not after:
            return None
        if before[1:] == after[1:]:
            return after[0] - before[0]
        return after[1] - before[0] + after[0]

    @property
    def verdict(self) -> str:
        if self.next_poweron_reason == CRASH_REASON or (self.new_crashes or 0) > 0:
            return "CRASH"
        return "CLEAN" if self.slept else "OPEN"


def to_annexb(payloads: list[bytes]) -> bytes:
    """Join RTP H.264 payloads into an Annex-B stream."""
    stream = bytearray()
    for payload in payloads:
        kind = payload[0] & 0x1F
        if kind == NAL_STAP_A:
            for nal in split_stap(payload):
                stream += START_CODE + nal
        elif kind != NAL_FU_A:
            stream += START_CODE + payload
        else:
            if payload[1] & 0x80:
                stream += START_CODE + bytes([payload[0] & 0xE0 | payload[1] & 0x1F])
            stream += payload[2:]
    return bytes(stream)


def count_decode_errors(video: bytes) -> int | None:
    """Return the number of errors ffmpeg reports, or None without ffmpeg or video."""
    if not video or shutil.which("ffmpeg") is None:
        return None
    command = ["ffmpeg", "-nostdin", "-hide_banner", "-v", "error"]
    command += ["-f", "h264", "-i", "/dev/stdin", "-f", "null", "-"]
    result = subprocess.run(command, input=video, capture_output=True, check=False)
    errors = len(result.stderr.splitlines())
    return errors or int(result.returncode != 0)


class Analyzer:
    """Collects the sessions from packets in the order of their time."""

    def __init__(self) -> None:
        self.sessions: list[Session] = []
        self._camera: str | None = None
        self._fetch = b""
        self._streams: dict[tuple, tuple[StreamCutter, JsonSplitter]] = {}
        self._crashes: list[int] | None = None
        self._video_port: int | None = None
        self._kcp = KcpReceiver()
        self._decoder: RecordDecoder | None = None
        self._timeline = VideoTimeline()
        self._payloads: list[bytes] = []

    def feed(self, packet: Packet) -> None:
        if packet.protocol == TCP and CMD_PORT in (packet.source[1], packet.target[1]):
            cutter, splitter = self._streams.setdefault(
                packet.flow, (StreamCutter(), JsonSplitter())
            )
            for message in splitter.feed(cutter.feed(packet)):
                self._on_message(message, packet)
        if not self.sessions or packet.source[0] != self._camera:
            return
        session, payload = self.sessions[-1], packet.payload
        if packet.protocol == TCP:
            session.fetched |= payload.startswith(self._fetch)
            session.uploads += payload.startswith(b"PUT ")
            return
        if payload[:2] == STUN_MAGIC:
            self._on_stun(session, payload)
        if packet.target[1] == self._video_port:
            self._on_video(session, packet)
        if not payload.startswith(b'{"what"'):
            session.last_packet = max(session.last_packet, packet.time - session.start)

    def finish(self) -> list[Session]:
        self._close_video()
        return self.sessions

    def _on_message(self, message: dict, packet: Packet) -> None:
        what = message.get("what")
        if what == REGISTER and packet.target[1] == CMD_PORT:
            self._on_register(message, packet)
        elif not self.sessions:
            return
        elif what == SESSION and "pk" in message:
            self._video_port = message.get("video_port")
            self._decoder = RecordDecoder(message["pk"].encode())
        elif what == SLEEP_REPORT and packet.target[1] == CMD_PORT:
            self.sessions[-1].slept = True
        elif what == STATUS and isinstance(message.get("info"), dict):
            self._on_status(message["info"])

    def _on_register(self, message: dict, packet: Packet) -> None:
        self._close_video()
        self._camera = packet.source[0]
        self._fetch = f"GET /device_check/{message.get('uid')} ".encode()
        reason = message.get("poweron_reason")
        if self.sessions:
            self.sessions[-1].next_poweron_reason = reason
        self.sessions.append(
            Session(
                packet.time,
                str(message.get("wakeup_type")),
                reason,
                crashes_before=self._crashes,
            )
        )

    def _on_status(self, info: dict) -> None:
        counters = info.get("reset_counnts")
        if not isinstance(counters, list) or not counters:
            return
        self._crashes = [value >> 16 for value in counters]
        current = self.sessions[-1]
        current.crashes_before = current.crashes_before or self._crashes
        if len(self.sessions) > 1 and self.sessions[-2].crashes_after is None:
            self.sessions[-2].crashes_after = self._crashes

    @staticmethod
    def _on_stun(session: Session, payload: bytes) -> None:
        try:
            message = json.loads(payload[12:])
        except ValueError:
            return
        command = str(message.get("cmd"))
        if command == "login":
            command = "login-p2p" if "localIP" in message else "login-stun"
        session.stun[command] = session.stun.get(command, 0) + 1

    def _on_video(self, session: Session, packet: Packet) -> None:
        if session.first_media is None:
            session.first_media = packet.time
        session.last_media = packet.time
        _, records = self._kcp.feed(packet.payload, packet.time)
        for record, lost in records:
            if lost:
                self._timeline.resync()
            decoded = self._decoder.decode(record) if self._decoder else None
            if decoded is None:
                session.bad_records += 1
                continue
            packets = self._timeline.push(*decoded, packet.time)
            if packets:
                session.frames += 1
                self._payloads += [item.payload for item in packets]

    def _close_video(self) -> None:
        if self.sessions:
            self.sessions[-1].video = to_annexb(self._payloads)
        self._payloads = []
        self._kcp, self._timeline = KcpReceiver(), VideoTimeline()


def analyze(captures: list[Path]) -> list[Session]:
    """Return the sessions of the captures, without the restarts that follow a crash."""
    analyzer = Analyzer()
    packets = [packet for path in captures for packet in read_packets(path)]
    for packet in sorted(packets, key=lambda packet: packet.time):
        analyzer.feed(packet)
    sessions = analyzer.finish()
    for session in sessions:
        session.decode_errors = count_decode_errors(session.video)
    return [
        session
        for session in sessions
        if session.poweron_reason != CRASH_REASON
        or session.wakeup_type != CRASH_WAKEUP
    ]


def describe(session: Session) -> dict:
    """Return the report of a session; it names no identifier, key or address."""
    values = {
        key: value
        for key, value in asdict(session).items()
        if key not in ("video", "first_media", "last_media")
    }
    return {
        "verdict": session.verdict,
        "time": time.strftime("%F %T", time.localtime(session.start)),
        "media_seconds": round(session.media_seconds, 2),
        "new_crashes": session.new_crashes,
        **values,
        "last_packet": round(session.last_packet, 2),
    }


def format_line(session: Session) -> str:
    def first(counters: list[int] | None) -> str:
        return str(counters[0]) if counters else "?"

    errors = "?" if session.decode_errors is None else session.decode_errors
    return (
        f"{time.strftime('%T', time.localtime(session.start))} {session.verdict:5} "
        f"fetched={'yes' if session.fetched else 'no'} "
        f"video={session.media_seconds:.1f}s frames={session.frames} "
        f"bad_records={session.bad_records} decode_errors={errors} "
        f"crashes={first(session.crashes_before)}->{first(session.crashes_after)} "
        f"reason={session.poweron_reason} next_reason={session.next_poweron_reason} "
        f"uploads={session.uploads} stun={session.stun} last={session.last_packet:.2f}s"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("captures", type=Path, nargs="+")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    for session in analyze(args.captures):
        print(json.dumps(describe(session)) if args.json else format_line(session))
    return 0


if __name__ == "__main__":
    sys.exit(main())
