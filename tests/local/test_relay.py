import asyncio
import hashlib
import importlib.util
import json
from pathlib import Path
import sys
from types import ModuleType

import pytest
from test_media import IDR, PK, SLICE, STAP, record

ROOT = Path(__file__).resolve().parents[2] / "custom_components" / "aiwit"


def load_relay():
    """Load relay.py in a package that does not import Home Assistant."""
    package = ModuleType("aiwit_relay_test")
    package.__path__ = [str(ROOT)]
    sys.modules[package.__name__] = package
    spec = importlib.util.spec_from_file_location("aiwit_relay_test.relay", ROOT / "relay.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


relay = load_relay()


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


async def wait_for(condition):
    async with asyncio.timeout(5):
        while not condition():
            await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_viewer_receives_video_and_reports_back(monkeypatch):
    monkeypatch.setattr(relay, "SYNC_INTERVAL", 0.05)
    loop = asyncio.get_running_loop()
    endpoints = [
        await loop.create_datagram_endpoint(FakeRelay, local_addr=("127.0.0.1", 0))
        for _ in range(2)
    ]
    (video_transport, video), (speak_transport, speak) = endpoints
    packets = []
    viewer = relay.RelayViewer(
        host="127.0.0.1",
        video_port=video_transport.get_extra_info("sockname")[1],
        speak_port=speak_transport.get_extra_info("sockname")[1],
        pk=PK,
        app_udid="app",
        camera_udid="cam",
        socket_key="key",
        on_video=packets.append,
    )
    await viewer.start()
    try:
        await wait_for(lambda: len(video.messages) >= 2)
        assert video.messages[0] == {
            "cmd": "sync",
            "udid": "app",
            "peer": "cam",
            "type": "udp",
            "from": 1,
            "k": "0" + hashlib.md5(b"keyappsync").hexdigest(),
        }
        assert speak.messages == []

        video.transport.sendto(b'{"cmd":"sync","err_on":0}', video.peer)
        for seq, ts, payload in ((0, 0, STAP), (2, 67, SLICE), (1, 0, IDR), (3, 134, SLICE)):
            video.transport.sendto(record(ts, payload, seq=seq + 10), video.peer)
        await wait_for(lambda: packets and speak.messages)
        assert speak.messages[0]["cmd"] == "rdsession-heartbeat"
        assert speak.messages[0]["net_mode"] == 1
    finally:
        await viewer.stop()
        video_transport.close()
        speak_transport.close()
    received = len(video.messages)
    await asyncio.sleep(0.15)
    assert len(video.messages) == received
