import asyncio
import hashlib
import importlib.util
import json
from pathlib import Path
import sys
from types import ModuleType

import pytest
import pytest_asyncio
from test_media import AAC, IDR, PK, SLICE, STAP, adts, record
from test_rtsp import encoded_tone, encoded_video, play

ROOT = Path(__file__).resolve().parents[2] / "custom_components" / "aiwit"


def load_modules():
    """Load relay.py and local/rtsp.py in a package that does not import Home Assistant."""
    package = ModuleType("aiwit_relay_test")
    package.__path__ = [str(ROOT)]
    sys.modules[package.__name__] = package
    spec = importlib.util.spec_from_file_location("aiwit_relay_test.relay", ROOT / "relay.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module, importlib.import_module("aiwit_relay_test.local.rtsp")


relay, rtsp = load_modules()
SYNC_INTERVAL = relay.SYNC_INTERVAL


def rec(seq):
    return bytes([0x80, 96]) + (seq & 0xFFFF).to_bytes(2, "big") + bytes(8)


def feed(buffer, sequences):
    return [
        (int.from_bytes(data[2:4], "big"), lost)
        for seq in sequences
        for data, lost in buffer.push(rec(seq))
    ]


def test_swapped_records_are_put_in_order_across_the_wrap():
    out = feed(relay.ReorderBuffer(), [65534, 0, 65535, 1, 1, 65535, 2])
    assert out == [(65534, False), (65535, False), (0, False), (1, False), (2, False)]


def test_missing_record_is_reported_once():
    out = feed(relay.ReorderBuffer(), [5, *range(7, 18)])
    assert out[0] == (5, False)
    assert out[1] == (7, True)
    assert [seq for seq, _ in out[1:]] == list(range(7, 18))
    assert not any(lost for _, lost in out[2:])


def test_restarted_sequence_is_followed():
    assert feed(relay.ReorderBuffer(), [30000, 3, 4]) == [(30000, False), (3, True), (4, False)]


class FakeRelay(asyncio.DatagramProtocol):
    def __init__(self):
        self.messages = []
        self.peer = None

    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data, addr):
        self.messages.append(json.loads(data))
        self.peer = addr

    @property
    def port(self):
        return self.transport.get_extra_info("sockname")[1]

    def send(self, data):
        self.transport.sendto(data, self.peer)


async def wait_for(condition):
    async with asyncio.timeout(5):
        while not condition():
            await asyncio.sleep(0.01)


@pytest_asyncio.fixture
async def ports(monkeypatch):
    """The video, audio and speak port of a relay."""
    monkeypatch.setattr(relay, "SYNC_INTERVAL", 0.05)
    loop = asyncio.get_running_loop()
    endpoints = [
        await loop.create_datagram_endpoint(FakeRelay, local_addr=("127.0.0.1", 0))
        for _ in range(3)
    ]
    yield [protocol for _, protocol in endpoints]
    for transport, _ in endpoints:
        transport.close()


def make_viewer(ports, on_video, on_audio, timeline=None, **changes):
    video, audio, speak = ports
    options = {
        "host": "127.0.0.1",
        "video_port": video.port,
        "audio_port": audio.port,
        "speak_port": speak.port,
        "pk": PK,
        "app_udid": "app",
        "camera_udid": "cam",
        "socket_key": "key",
        "timeline": timeline or relay.VideoTimeline(),
        "unknown_audio": relay.UnknownAudioReport(),
        "on_video": on_video,
        "on_audio": on_audio,
    }
    return relay.RelayViewer(**options | changes)


def sound_record(ts, payload=None, seq=0):
    return record(ts, adts() if payload is None else payload, seq, mark=0xE1)


@pytest.mark.asyncio
async def test_viewer_receives_video_and_reports_back(ports):
    video, audio, speak = ports
    packets = []
    viewer = make_viewer(ports, packets.append, print)
    await viewer.start()
    try:
        await wait_for(lambda: len(video.messages) >= 2 and len(audio.messages) >= 2)
        sync = {
            "cmd": "sync",
            "udid": "app",
            "peer": "cam",
            "type": "udp",
            "k": "0" + hashlib.md5(b"keyappsync").hexdigest(),
        }
        assert video.messages[0] == {**sync, "from": 1}
        assert audio.messages[0] == {**sync, "from": 2}
        assert video.peer != audio.peer
        assert speak.messages == []

        video.send(b'{"cmd":"sync","err_on":0}')
        for seq, ts, payload in ((0, 0, STAP), (2, 67, SLICE), (1, 0, IDR), (3, 134, SLICE)):
            video.send(record(ts, payload, seq=seq + 10))
        await wait_for(lambda: packets and speak.messages)
        assert speak.messages[0]["cmd"] == "rdsession-heartbeat"
        assert speak.messages[0]["net_mode"] == 1
    finally:
        await viewer.stop()
    received = len(video.messages), len(audio.messages)
    await asyncio.sleep(0.15)
    assert (len(video.messages), len(audio.messages)) == received


@pytest.mark.parametrize("starts", [(6236, 800), (800, 800)])
@pytest.mark.asyncio
async def test_sound_is_placed_on_the_timeline_of_the_video(ports, starts):
    video, audio, _ = ports
    packets, sounds = [], []
    timeline = relay.VideoTimeline()
    for start in starts:
        viewer = make_viewer(ports, packets.append, sounds.append, timeline)
        pictures, heard = len(packets), len(sounds)
        video.peer = audio.peer = None
        await viewer.start()
        try:
            await wait_for(lambda: video.peer and audio.peer)
            video.send(record(start, IDR))
            video.send(record(start + 500, SLICE, seq=1))
            await wait_for(lambda: len(packets) >= pictures + 2)
            audio.send(b'{"cmd":"sync","err_on":0}')
            audio.send(b"")
            audio.send(b"\x80\xe1")
            # The relay can repeat a frame; frames 1 and 2 arrive swapped.
            for index in (0, 0, 2, 1, 3):
                audio.send(sound_record(start + index * 128, seq=index))
            await wait_for(lambda: len(sounds) >= heard + 3)
        finally:
            await viewer.stop()
    assert {packet.payload for packet in sounds} == {AAC}
    first, second = (packet.timestamp for packet in packets if packet.payload == IDR)
    assert second > packets[1].timestamp
    assert [packet.timestamp for packet in sounds] == [
        begin + index * 128 * 90 for begin in (first, second) for index in (0, 2, 3)
    ]


@pytest.mark.parametrize("port", [0, None, "", "none", -1, 70000, []])
@pytest.mark.asyncio
async def test_viewer_without_a_usable_audio_port_has_video(ports, port):
    video, audio, speak = ports
    packets = []
    viewer = make_viewer(ports, packets.append, print, audio_port=port)
    await viewer.start()
    try:
        assert not viewer.receives_audio
        await wait_for(lambda: video.messages)
        video.send(record(0, IDR))
        await wait_for(lambda: packets and speak.messages)
    finally:
        await viewer.stop()
    assert audio.messages == []


@pytest.mark.parametrize(("has_sound", "syncs"), [(False, 5), (True, 2)])
@pytest.mark.asyncio
async def test_audio_sync_is_repeated_sooner_until_there_is_sound(
    ports, monkeypatch, has_sound, syncs
):
    monkeypatch.setattr(relay, "SYNC_INTERVAL", SYNC_INTERVAL)
    video, audio, _ = ports
    viewer = make_viewer(ports, print, print)
    await viewer.start()
    try:
        assert viewer.receives_audio
        await wait_for(lambda: audio.peer)
        if has_sound:
            audio.send(sound_record(0))
        await asyncio.sleep(2.25)
        assert (len(video.messages), len(audio.messages)) == (2, syncs)
    finally:
        await viewer.stop()


@pytest.mark.asyncio
async def test_sound_alone_is_no_video_and_ends_with_the_viewer(ports, monkeypatch):
    monkeypatch.setattr(relay, "HEARTBEAT_INTERVAL", 0.01)
    video, audio, speak = ports
    packets, sounds = [], []
    viewer = make_viewer(ports, packets.append, sounds.append)
    await viewer.start()
    try:
        await wait_for(lambda: video.peer and audio.peer)
        video.send(record(0, IDR))
        await wait_for(lambda: packets and speak.messages)
        speak.messages.clear()
        viewer.last_media_at = 0
        audio.send(sound_record(128))
        await wait_for(lambda: sounds)
        await asyncio.sleep(0.15)
        assert viewer.last_media_at == 0
        assert speak.messages == []
    finally:
        await viewer.stop()
    video.send(record(67, SLICE, seq=1))
    audio.send(sound_record(256))
    await asyncio.sleep(0.1)
    assert len(packets) == len(sounds) == 1


@pytest.mark.asyncio
async def test_stream_goes_on_in_the_next_session(ports):
    video, audio, _ = ports
    hub = rtsp.VideoHub()
    timeline = relay.VideoTimeline()
    heard, received, subscription = [], [], None

    def on_audio(packet):
        heard.append(packet)
        hub.push_audio(packet)

    for session in range(2):
        pictures = []

        def on_video(packet, pictures=pictures):
            pictures.append(packet)
            hub.push(packet)

        viewer = make_viewer(ports, on_video, on_audio, timeline)
        video.peer = audio.peer = None
        await viewer.start()
        try:
            await wait_for(lambda: video.peer and audio.peer)
            for seq, (ms, payload) in enumerate(((0, STAP), (0, IDR), (500, SLICE))):
                video.send(record(800 + ms, payload, seq=seq))
            await wait_for(lambda: len(pictures) == 3)
            subscription = subscription or hub.subscribe()
            for index in range(4):
                audio.send(sound_record(800 + index * 128, seq=index))
            await wait_for(lambda: len(heard) == 4 * (session + 1))
        finally:
            await viewer.stop()
    while subscription.next_timestamp is not None:
        received.append(await anext(subscription))
    for kind in (relay.VideoPacket, relay.AudioPacket):
        stamps = [packet.timestamp for packet in received if isinstance(packet, kind)]
        assert stamps == sorted(stamps)
    assert sum(packet.payload == AAC for packet in received) >= 7


@pytest.mark.asyncio
async def test_unsupported_sound_is_reported_once_per_camera(ports, caplog):
    video, audio, _ = ports
    report = relay.UnknownAudioReport()
    for session in range(2):
        packets, sounds = [], []
        viewer = make_viewer(ports, packets.append, sounds.append, unknown_audio=report)
        video.peer = audio.peer = None
        await viewer.start()
        try:
            await wait_for(lambda: video.peer and audio.peer)
            audio.send(sound_record(0, b"\x01" * 100))
            await asyncio.sleep(0.05)
            assert caplog.text.count("unsupported format") == session
            video.send(record(0, IDR))
            await wait_for(lambda: packets)
            for _ in range(2):
                audio.send(sound_record(0, b"\x01" * 100))
            audio.send(sound_record(128))
            await wait_for(lambda: sounds)
        finally:
            await viewer.stop()
        assert caplog.text.count("unsupported format") == 1


@pytest.mark.asyncio
async def test_rtsp_client_plays_the_sound_of_the_relay(ports):
    video, audio, _ = ports
    hub = rtsp.VideoHub(idle_timeout=0.5)
    server = rtsp.RtspServer(hub, host="127.0.0.1", port=0, audio=True)
    viewer = make_viewer(ports, hub.push, hub.push_audio)
    start = 804
    events = []
    for index, nals in enumerate(encoded_video(80)):
        events += [(index * 100, video, nal) for nal in nals]
    events += [(i * 128, audio, adts(data)) for i, data in enumerate(encoded_tone(62))]
    sequences = {video: 0, audio: 0}
    await server.start()
    await viewer.start()
    player = None
    try:
        await wait_for(lambda: video.peer and audio.peer)
        for ms, port, payload in sorted(events, key=lambda event: event[0]):
            mark = 0xE0 if port is video else 0xE1
            port.send(record(start + ms, payload, sequences[port], mark=mark))
            sequences[port] += 1
            await asyncio.sleep(0.005)
            if player is None and ms >= 300:
                player = asyncio.create_task(
                    asyncio.to_thread(play, f"rtsp://127.0.0.1:{server.port}/aiwit")
                )
        async with asyncio.timeout(15):
            pictures, sounds = await player
    finally:
        await viewer.stop()
        await server.stop()
    assert len(pictures) >= 78
    times = [at for at, _ in sounds]
    assert max(b - a for a, b in zip(times, times[1:])) < 0.2
    assert min(max(level for at, level in sounds if t < at < t + 1) for t in range(1, 7)) > 0.3
    assert abs(pictures[-1] - times[-1]) < 0.4
