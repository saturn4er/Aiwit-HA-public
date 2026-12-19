"""The camera emulator against the real servers, without Home Assistant."""

import asyncio
import contextlib
import importlib.util
import sys
from pathlib import Path

import pytest
from local import control
from local.control import ControlServer, ServerConfig
from local.dns import DnsServer
from local.media import MediaReceiver
from local.rtsp import VideoHub
from test_control import UID, free_ports

PATH = Path(__file__).parents[2] / "tools" / "fake_camera.py"
SPEC = importlib.util.spec_from_file_location("fake_camera", PATH)
fake_camera = importlib.util.module_from_spec(SPEC)
sys.modules["fake_camera"] = fake_camera
SPEC.loader.exec_module(fake_camera)

SPS = bytes.fromhex("6742001f95a814016e40")
PPS = bytes.fromhex("68ce3c80")


def annexb(gops=4, length=10):
    nals = []
    for gop in range(gops):
        nals += [SPS, PPS, b"\x65\x88" + bytes([gop + 1]) * 5000]
        nals += [b"\x41\x9a" + bytes([i + 1]) * 300 for i in range(length - 1)]
    return b"".join(b"\0\0\0\1" + nal for nal in nals)


class Lab:
    """The servers of the full-local mode and one emulated camera."""

    def __init__(self, **settings):
        dns, http, cmd, udp, stun, enc, video, audio, speak, p2p, self.dead = free_ports(11)
        self.hellos, self.properties, self.gone, self.packets = [], [], [], []
        self.sounds, self.answers, self.confirmed = [], [], []
        config = ServerConfig(
            "127.0.0.1", http, cmd, udp, p2p, stun, enc, video, audio, speak
        )
        self.hub = VideoHub()
        self.control = ControlServer(
            config,
            on_hello=self.hellos.append,
            on_key=lambda pk: self.media.set_key(pk),
            on_properties=lambda _, values: self.properties.append(values),
            on_disconnect=self.gone.append,
            on_property_set=lambda _, values, ok: self.confirmed.append((values, ok)),
            on_card_formatted=lambda _, answer: self.answers.append(answer),
            host="127.0.0.1",
        )
        self.media = MediaReceiver(
            on_video=self._on_video,
            on_audio=self.sounds.append,
            host="127.0.0.1",
            video_port=video,
            audio_port=audio,
            speak_port=speak,
        )
        self.dns = DnsServer(
            hosts=["api.gdxp.com"],
            answer_ip="127.0.0.1",
            upstream="127.0.0.1",
            host="127.0.0.1",
            port=dns,
        )
        if settings.pop("stale", False):
            settings["stale_cmd"] = ("127.0.0.1", self.dead)
        options = {
            "fps": 100,
            "loss": 0.05,
            "keepalive": 0.2,
            "wake_delay": 0,
            "seed": 1,
            **settings,
        }
        self.camera = fake_camera.FakeCamera(
            fake_camera.Settings("127.0.0.1", dns, http_port=http, **options),
            fake_camera.read_frames(annexb()),
        )

    def _on_video(self, packet):
        self.packets.append(packet)
        self.hub.push(packet)

    async def __aenter__(self):
        for server in (self.control, self.media, self.dns):
            await server.start()
        self.task = asyncio.create_task(self.camera.run())
        return self

    async def __aexit__(self, *exc):
        self.task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self.task
        for server in (self.dns, self.media, self.control):
            await server.stop()


async def until(condition, timeout=8):
    async with asyncio.timeout(timeout):
        while not condition():
            await asyncio.sleep(0.01)


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    monkeypatch.setattr(fake_camera, "FALLING_ASLEEP", 0.1)
    monkeypatch.setattr(control, "_WAKE_PAUSES", (0.0, 0.1))


@pytest.mark.asyncio
async def test_session_from_wake_to_sleep():
    async with Lab() as lab:
        await until(lambda: len(lab.packets) > 600)
        (hello,) = lab.hellos
        assert (hello.uid, hello.wakeup_type) == (UID, "WIFI")
        assert {"battery_level": 87, "rssi": -58} in lab.properties
        assert lab.hub.last_keyframe.startswith(b"\0\0\0\1" + SPS)
        assert lab.camera.stats.retransmits
        assert {p.payload for p in lab.sounds} == {fake_camera.SILENCE[7:]}
        assert lab.camera.stats.dropped_frames == 0
        assert lab.camera.stats.speak_replies >= 1

        lab.control.end_session()
        await until(lambda: lab.camera.stats.state == "asleep")
        await until(lambda: lab.gone == [UID])

        lab.camera.press("RING")
        await until(lambda: len(lab.hellos) == 2)
        assert lab.hellos[1].wakeup_type == "RING"
        frames = lab.camera.stats.frames
        await asyncio.sleep(0.1)
        assert lab.camera.stats.frames == frames
        lab.control.end_session()
        await until(lambda: lab.camera.stats.missed_accepts == 1)


@pytest.mark.asyncio
async def test_missing_acks_stall_the_video(monkeypatch):
    monkeypatch.setattr("local.media.KcpReceiver._reply", lambda *args: b"")
    async with Lab(loss=0) as lab:
        await until(lambda: lab.camera.stats.dropped_frames > 20)
        assert lab.camera.stats.acked == 0
        assert len(lab.packets) <= 64


@pytest.mark.asyncio
async def test_restart_replaces_the_stale_cmd_address():
    async with Lab(stale=True) as lab:
        await until(lambda: lab.camera.stats.stale_dials == 1)
        lab.camera.press("RING")
        await until(lambda: lab.camera.stats.stale_dials == 2)
        assert not lab.hellos

        lab.camera.press("OTHER")
        await until(lambda: lab.hellos)
        assert lab.hellos[0].wakeup_type == "OTHER"


@pytest.mark.asyncio
async def test_motion_level_survives_the_sleep():
    async with Lab() as lab:
        lab.control.motion_level = 15
        await until(lambda: any(p.get("PIR") == 15 for p in lab.properties))
        lab.control.set_property("PIR", 0)
        await until(lambda: lab.camera.motion_level == 0)
        lab.control.motion_level = 0
        lab.control.end_session()
        await until(lambda: any(p.get("sd_size") == 7385 for p in lab.properties))
        await until(lambda: lab.gone == [UID])
        lab.properties.clear()
        lab.camera.press("RING")
        await until(lambda: any(p.get("PIR") == 0 for p in lab.properties))
        assert lab.camera.motion_level == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(("error", "free"), [(0, 7385), (-3, 6658)])
async def test_card_is_formatted(error, free):
    async with Lab(format_seconds=0.1, format_error=error) as lab:
        await until(lambda: lab.camera.stats.state == "streaming")
        lab.control.format_card()
        await until(lambda: lab.answers)
        (answer,) = lab.answers
        assert (answer["err_no"], answer["ret"]) == (error, error)
        assert answer["info"] == {"tf_volume": 7385, "tf_free_space": free}


@pytest.mark.asyncio
async def test_settings_change_in_a_session_without_video():
    async with Lab() as lab:
        await until(lambda: lab.hellos)
        lab.control.end_session()
        await until(lambda: lab.gone == [UID])
        frames = lab.camera.stats.frames

        lab.control.streams = False
        lab.control.request_wake()
        assert lab.control.is_waking
        await until(lambda: len(lab.hellos) == 2)
        assert not lab.control.is_waking
        lab.control.set_property("PIR", 1792)
        lab.control.set_property("ring_volume", 30)
        await until(lambda: len(lab.confirmed) == 2)
        assert lab.confirmed == [({"PIR": 1792}, True), ({"ring_volume": 30}, True)]
        lab.control.end_session()
        await until(lambda: len(lab.gone) == 2)
        assert (lab.camera.motion_level, lab.camera.ring_volume) == (7, 30)
        assert lab.camera.stats.frames == frames
