"""In-memory stand-ins for relay.py and local/dns.py, control.py, media.py and rtsp.py."""

from __future__ import annotations

from dataclasses import dataclass, field
import sys
import time
from types import ModuleType
from typing import Any, ClassVar


@dataclass(frozen=True)
class ServerConfig:
    advertise_ip: str
    pk: str
    http_port: int = 8100
    cmd_port: int = 8888
    udp_port: int = 25050
    stun_port: int = 17051
    p2p_enc_port: int = 37051
    video_port: int = 34038
    audio_port: int = 33423
    speak_port: int = 39037


@dataclass(frozen=True)
class CameraHello:
    uid: str
    wakeup_type: str | None
    firmware: str | None = None
    mac: str | None = None
    remote_ip: str = "192.0.2.50"
    raw: dict = field(default_factory=dict)


@dataclass(frozen=True)
class VideoPacket:
    payload: bytes
    timestamp: int
    marker: bool


class FakeServer:
    """Records its arguments and whether it currently holds its ports."""

    created: ClassVar[list[FakeServer]] = []
    start_error: ClassVar[dict[type, BaseException]] = {}

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self.args = args
        self.kwargs = kwargs
        self.running = False
        FakeServer.created.append(self)

    async def start(self) -> None:
        if error := FakeServer.start_error.get(type(self)):
            raise error
        self.running = True

    async def stop(self) -> None:
        self.running = False

    @classmethod
    def last(cls) -> Any:
        return next(s for s in reversed(FakeServer.created) if type(s) is cls)

    @staticmethod
    def running_types() -> set[type]:
        return {type(s) for s in FakeServer.created if s.running}


class DnsServer(FakeServer):
    pass


class ControlServer(FakeServer):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.wakes = 0
        self.connected = False
        self.ring_volume = 55
        self.volumes: list[int] = []
        self.ended = 0

    def request_wake(self) -> None:
        self.wakes += 1

    def end_session(self) -> None:
        self.ended += 1

    def set_ring_volume(self, value: int) -> None:
        self.volumes.append(value)


class MediaReceiver(FakeServer):
    pass


class RtspServer(FakeServer):
    port = 8700


class RelayViewer(FakeServer):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.last_media_at = time.monotonic()


class VideoHub:
    def __init__(self) -> None:
        self.is_live = False
        self.viewer_count = 0
        self.last_keyframe: bytes | None = None
        self.pushed: list[VideoPacket] = []

    def push(self, pkt: VideoPacket) -> None:
        self.pushed.append(pkt)
        self.is_live = True


ALL_SERVERS = {DnsServer, ControlServer, MediaReceiver, RtspServer}


def install() -> None:
    for name, members in {
        "local.dns": (DnsServer,),
        "local.control": (ControlServer, CameraHello, ServerConfig),
        "local.media": (MediaReceiver, VideoPacket),
        "local.rtsp": (VideoHub, RtspServer),
        "relay": (RelayViewer,),
    }.items():
        module = ModuleType(f"custom_components.aiwit.{name}")
        for member in members:
            setattr(module, member.__name__, member)
        sys.modules[module.__name__] = module
