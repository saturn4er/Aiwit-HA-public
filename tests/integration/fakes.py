"""In-memory stand-ins for relay.py and local/dns.py, control.py, media.py and rtsp.py."""

from __future__ import annotations

from dataclasses import dataclass, field
import importlib.util
import sys
from pathlib import Path
import time
from types import ModuleType
from typing import Any, ClassVar


@dataclass(frozen=True)
class ServerConfig:
    advertise_ip: str
    http_port: int = 8100
    cmd_port: int = 8888
    udp_port: int = 25050
    p2p_port: int = 17051
    stun_port: int = 17052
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


class VideoTimeline:
    pass


class UnknownAudioReport:
    pass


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
        self.motion_level = 1
        self.properties: list[tuple[str, int]] = []
        self.volumes: list[int] = []
        self.ended = 0
        self.uploads = False
        self.is_camera_heard = False
        self.cancelled = 0
        self.formats = 0
        self.streams = True
        self.is_waking = False

    def request_wake(self) -> None:
        self.wakes += 1

    def cancel_wake(self) -> None:
        self.cancelled += 1

    def end_session(self) -> None:
        self.ended += 1

    @property
    def is_awake(self) -> bool:
        return self.connected

    def format_card(self) -> None:
        if not self.connected:
            raise ConnectionError
        self.formats += 1

    def set_property(self, category: str, value: int) -> None:
        if category == "ring_volume":
            self.volumes.append(value)
        else:
            self.properties.append((category, value))


class MediaReceiver(FakeServer):
    key: bytes | None = None

    def set_key(self, pk: bytes) -> None:
        self.key = pk


class SnapshotServer(FakeServer):
    pass


class RtspServer(FakeServer):
    port = 8700


class RelayViewer(FakeServer):
    receives_audio = True

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.last_media_at = time.monotonic()


class VideoHub:
    def __init__(self) -> None:
        self.is_live = False
        self.viewer_count = 0
        self.last_keyframe: bytes | None = None
        self.pushed: list[VideoPacket] = []
        self.sounds: list = []
        self.expects_audio: bool | None = None
        self.aborted = 0

    def abort_waiting(self) -> None:
        self.aborted += 1

    def push(self, pkt: VideoPacket) -> None:
        self.pushed.append(pkt)
        self.is_live = True

    def expect_audio(self, expected: bool) -> None:
        self.expects_audio = expected

    def push_audio(self, pkt: Any) -> None:
        self.sounds.append(pkt)


ALL_SERVERS = {DnsServer, ControlServer, MediaReceiver, RtspServer, SnapshotServer}


def install() -> None:
    for name, members in {
        "local.dns": (DnsServer,),
        "local.control": (ControlServer, CameraHello, ServerConfig),
        "local.media": (MediaReceiver, UnknownAudioReport, VideoPacket, VideoTimeline),
        "local.rtsp": (VideoHub, RtspServer),
        "local.snapshot": (SnapshotServer,),
        "relay": (RelayViewer,),
    }.items():
        module = ModuleType(f"custom_components.aiwit.{name}")
        for member in members:
            setattr(module, member.__name__, member)
        sys.modules[module.__name__] = module
    sys.modules["custom_components.aiwit.local.snapshot"].SNAPSHOT_PORT = 80
    # A plain function; the tests use the real one.
    local = Path(__file__).parents[2] / "custom_components" / "aiwit" / "local"
    for name, members in {
        "dns": ("is_local_client",),
    }.items():
        spec = importlib.util.spec_from_file_location(f"_real_{name}", local / f"{name}.py")
        real = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = real
        spec.loader.exec_module(real)
        for member in members:
            setattr(sys.modules[f"custom_components.aiwit.local.{name}"], member, getattr(real, member))
