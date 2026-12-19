import asyncio
import base64
import contextlib
import inspect
import re
import socket
import struct
import time
from fractions import Fraction

import av
import numpy as np
import pytest
import pytest_asyncio

from local import rtsp
from local.media import AudioPacket, VideoPacket
from local.rtsp import RtspServer, VideoHub

SPS = bytes.fromhex("6742001f95a814016e40")
PPS = bytes.fromhex("68ce3c80")
STAP = b"\x78" + b"".join(len(n).to_bytes(2, "big") + n for n in (SPS, PPS))
SC = b"\0\0\0\1"


def gop(index=0, frames=4):
    """SPS/PPS, an IDR in two fragments and P slices."""
    ts = index * frames * 6000
    tag = bytes([index & 0xFF])
    packets = [
        VideoPacket(STAP, ts, False),
        VideoPacket(b"\x7c\x85\x88" + tag, ts, False),
        VideoPacket(b"\x7c\x45\x99", ts, True),
    ]
    for i in range(1, frames):
        packets.append(VideoPacket(b"\x41\x9a" + tag + bytes([i]), ts + i * 6000, True))
    return packets


def feed(hub, packets):
    for packet in packets:
        hub.push(packet)


async def take(stream, count):
    async with asyncio.timeout(2):
        return [await anext(stream) for _ in range(count)]


class Client:
    def __init__(self, port):
        self.port = port
        self.cseq = 0
        self.url = f"rtsp://127.0.0.1:{port}/aiwit"

    async def open(self):
        self.reader, self.writer = await asyncio.open_connection("127.0.0.1", self.port)
        return self

    async def request(self, method, url=None, **headers):
        self.cseq += 1
        lines = [f"{method} {url or self.url} RTSP/1.0", f"CSeq: {self.cseq}"]
        lines += [f"{k}: {v}" for k, v in headers.items()]
        self.writer.write(("\r\n".join(lines) + "\r\n\r\n").encode())
        return await self.response()

    async def response(self):
        async with asyncio.timeout(3):
            head = (await self.reader.readuntil(b"\r\n\r\n")).decode()
            lines = head.split("\r\n")
            headers = dict(line.split(": ", 1) for line in lines[1:] if line)
            body = await self.reader.readexactly(int(headers.get("Content-Length", 0)))
        assert headers["CSeq"] == str(self.cseq)
        return int(lines[0].split()[1]), headers, body.decode()

    async def play(self, transport="RTP/AVP/TCP;unicast;interleaved=0-1"):
        status, headers, _ = await self.request(
            "SETUP", self.url + "/trackID=0", Transport=transport
        )
        assert status == 200
        self.session = headers["Session"].split(";")[0]
        return await self.request("PLAY", Session=self.session)

    async def rtp(self):
        async with asyncio.timeout(3):
            head = await self.reader.readexactly(4)
            assert head[:1] == b"$"
            data = await self.reader.readexactly(int.from_bytes(head[2:], "big"))
        return {
            "channel": head[1],
            "marker": data[1] >> 7,
            "pt": data[1] & 0x7F,
            "seq": int.from_bytes(data[2:4], "big"),
            "ts": int.from_bytes(data[4:8], "big"),
            "ssrc": data[8:12],
            "payload": data[12:],
        }


@pytest_asyncio.fixture
async def served():
    hub = VideoHub(idle_timeout=0.5)
    server = RtspServer(hub, host="127.0.0.1", port=0, describe_timeout=0.3)
    await server.start()
    yield hub, server
    async with asyncio.timeout(3):
        await server.stop()


@pytest.mark.asyncio
async def test_last_keyframe_is_annexb():
    hub = VideoHub()
    assert hub.last_keyframe is None and not hub.is_live
    feed(hub, gop(7))
    assert hub.is_live
    assert hub.last_keyframe == SC + SPS + SC + PPS + SC + b"\x65\x88\x07\x99"


@pytest.mark.asyncio
async def test_subscriber_starts_at_current_gop_and_follows():
    hub = VideoHub()
    feed(hub, gop(0) + gop(1))
    stream = hub.subscribe()
    feed(hub, gop(2)[:2])
    assert await take(stream, 8) == gop(1) + gop(2)[:2]


@pytest.mark.asyncio
async def test_subscriber_without_stream_waits_for_a_keyframe():
    hub = VideoHub()
    stream = hub.subscribe()
    feed(hub, gop(0)[3:] + gop(1))
    assert await take(stream, 6) == gop(1)


@pytest.mark.asyncio
async def test_parameter_sets_are_added_when_the_gop_lacks_them():
    hub = VideoHub()
    feed(hub, gop(0) + gop(1)[1:])
    first, second = await take(hub.subscribe(), 2)
    assert first == VideoPacket(STAP, second.timestamp, False)
    assert second == gop(1)[1]


@pytest.mark.asyncio
async def test_keyframe_after_a_truncated_unit_starts_a_new_gop():
    hub = VideoHub()
    feed(hub, gop(0)[:2] + gop(1))
    assert await take(hub.subscribe(), 6) == gop(1)


@pytest.mark.asyncio
async def test_slow_subscriber_skips_to_the_next_keyframe(monkeypatch):
    monkeypatch.setattr(rtsp, "_MAX_QUEUE_PACKETS", 10)
    hub = VideoHub()
    stream = hub.subscribe()
    feed(hub, gop(0) + gop(1) + gop(2))
    assert await take(stream, 6) == gop(2)


@pytest.mark.asyncio
async def test_subscription_ends_when_the_camera_goes_silent():
    hub = VideoHub(idle_timeout=0.1)
    feed(hub, gop(0))
    async with asyncio.timeout(2):
        assert [p async for p in hub.subscribe()] == gop(0)


@pytest.mark.asyncio
async def test_describe(served):
    hub, server = served
    feed(hub, gop(0))
    client = await Client(server.port).open()
    status, headers, _ = await client.request("OPTIONS")
    assert status == 200
    assert "GET_PARAMETER" in headers["Public"]
    status, headers, sdp = await client.request("DESCRIBE", Accept="application/sdp")
    assert status == 200
    assert headers["Content-Type"] == "application/sdp"
    assert "a=rtpmap:96 H264/90000" in sdp
    assert "profile-level-id=42001F" in sdp
    sprop = re.search(r"sprop-parameter-sets=(\S+)", sdp)[1]
    assert [base64.b64decode(p) for p in sprop.split(",")] == [SPS, PPS]


@pytest.mark.asyncio
async def test_describe_waits_for_the_stream(served):
    hub, server = served
    client = await Client(server.port).open()
    assert (await client.request("DESCRIBE"))[0] == 503
    pending = asyncio.create_task(client.request("DESCRIBE"))
    await asyncio.sleep(0.05)
    feed(hub, gop(0))
    assert (await pending)[0] == 200


@pytest.mark.asyncio
async def test_describe_requests_a_fresh_stream(monkeypatch):
    monkeypatch.setattr(rtsp, "_LIVE_WINDOW", 0.1)
    hub = VideoHub()
    viewers = []

    def wake():
        viewers.append(hub.viewer_count)
        raise RuntimeError("boom")

    server = RtspServer(hub, host="127.0.0.1", port=0, on_demand=wake, describe_timeout=1)
    await server.start()
    feed(hub, gop(0))
    client = await Client(server.port).open()
    assert (await client.request("DESCRIBE"))[0] == 200
    assert viewers == []
    await asyncio.sleep(0.15)
    pending = asyncio.create_task(client.request("DESCRIBE"))
    await asyncio.sleep(0.05)
    assert viewers == [1]
    feed(hub, gop(0)[3:])
    await asyncio.sleep(0.02)
    assert not pending.done()
    feed(hub, gop(1))
    assert (await pending)[0] == 200
    assert hub.viewer_count == 0
    await server.stop()


@pytest.mark.parametrize("abort", [False, True])
@pytest.mark.parametrize("unread", [b"", b"OPTIONS * RTSP/1.0\r\nCSeq: 9\r\n\r\n"])
@pytest.mark.asyncio
async def test_client_leaving_during_describe_stops_counting_at_once(abort, unread):
    hub = VideoHub()
    wakes = []
    server = RtspServer(hub, port=0, on_demand=lambda: wakes.append(1))
    await server.start()
    client = await Client(server.port).open()
    client.writer.write(f"DESCRIBE {client.url} RTSP/1.0\r\nCSeq: 1\r\n\r\n".encode() + unread)
    async with asyncio.timeout(1):
        while not hub.viewer_count:
            await asyncio.sleep(0.01)
    if abort:
        client.writer.transport.abort()
    else:
        client.writer.close()
    async with asyncio.timeout(0.3):
        while hub.viewer_count:
            await asyncio.sleep(0.01)
    assert wakes == [1]
    await server.stop()


@pytest.mark.asyncio
async def test_describe_fails_at_once_when_the_stream_is_refused():
    server = RtspServer(VideoHub(), port=0, on_demand=lambda: False)
    await server.start()
    client = await Client(server.port).open()
    async with asyncio.timeout(1):
        assert (await client.request("DESCRIBE"))[0] == 503
    await server.stop()


@pytest.mark.asyncio
async def test_aborted_wait_fails_and_the_next_one_waits_again():
    hub = VideoHub()
    for aborted in (True, False):
        waiting = asyncio.create_task(hub.wait_ready(1))
        await asyncio.sleep(0.01)
        if aborted:
            hub.abort_waiting()
        else:
            feed(hub, gop(0))
        assert await waiting is not aborted


def test_defaults():
    parameters = inspect.signature(RtspServer).parameters
    assert parameters["host"].default == "127.0.0.1"
    assert parameters["describe_timeout"].default == 30.0
    assert parameters["on_demand"].default is None


@pytest.mark.asyncio
async def test_viewer_count_follows_playing_clients(served):
    hub, server = served
    feed(hub, gop(0))
    clients = [await Client(server.port).open() for _ in range(2)]
    for client in clients:
        await client.play()
        await client.rtp()
    assert hub.viewer_count == 2
    clients[0].writer.close()
    async with asyncio.timeout(0.3):
        while hub.viewer_count != 1:
            await asyncio.sleep(0.01)
    async with asyncio.timeout(2):
        while hub.viewer_count:
            await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_play_sends_rtp_from_the_keyframe(served):
    hub, server = served
    feed(hub, gop(0))
    client = await Client(server.port).open()
    status, headers, _ = await client.play("RTP/AVP/TCP;unicast;interleaved=4-5")
    assert status == 200
    packets = [await client.rtp() for _ in range(6)]
    feed(hub, gop(1))
    packets += [await client.rtp() for _ in range(6)]
    expected = gop(0) + gop(1)
    assert [p["payload"] for p in packets] == [p.payload for p in expected]
    assert [p["ts"] for p in packets] == [p.timestamp for p in expected]
    assert [p["marker"] for p in packets] == [p.marker for p in expected]
    first = packets[0]["seq"]
    assert headers["RTP-Info"] == f"url={client.url}/trackID=0;seq={first};rtptime=0"
    assert [p["seq"] for p in packets] == [(first + i) & 0xFFFF for i in range(12)]
    assert {(p["channel"], p["pt"], p["ssrc"]) for p in packets} == {
        (4, 96, packets[0]["ssrc"])
    }


@pytest.mark.asyncio
async def test_requests_and_rtcp_while_playing(served):
    _, server = served
    client = await Client(server.port).open()
    await client.play()
    client.writer.write(b"$\x01\x00\x08" + b"\x80\xc9\x00\x01abcd")
    assert (await client.request("GET_PARAMETER", Session=client.session))[0] == 200
    assert (await client.request("TEARDOWN", Session=client.session))[0] == 200
    assert await client.reader.read() == b""


@pytest.mark.asyncio
async def test_udp_transport_is_refused_then_tcp_accepted(served):
    _, server = served
    client = await Client(server.port).open()
    status, _, _ = await client.request("SETUP", Transport="RTP/AVP;unicast;client_port=5000-5001")
    assert status == 461
    assert (await client.play("RTP/AVP;unicast;client_port=5-6,RTP/AVP/TCP;unicast"))[0] == 200


@pytest.mark.parametrize(
    ("method", "url", "status"),
    [
        ("DESCRIBE", "rtsp://h/other", 404),
        ("PLAY", None, 454),
        ("RECORD", None, 501),
        ("SETUP", None, 461),
    ],
)
@pytest.mark.asyncio
async def test_errors(served, method, url, status):
    _, server = served
    client = await Client(server.port).open()
    assert (await client.request(method, url))[0] == status


@pytest.mark.parametrize(
    "data", [b"\xff" * 200 + b"\r\n\r\n", b"GET / HTTP/1.1\r\n\r\n", b"A" * 100_000]
)
@pytest.mark.asyncio
async def test_garbage_closes_only_that_connection(served, data):
    _, server = served
    bad = await Client(server.port).open()
    bad.writer.write(data)
    async with asyncio.timeout(3):
        try:
            assert await bad.reader.read() == b""
        except ConnectionError:
            pass
    good = await Client(server.port).open()
    assert (await good.request("OPTIONS"))[0] == 200


@pytest.mark.asyncio
async def test_client_is_disconnected_when_the_camera_sleeps_and_can_return(served):
    hub, server = served
    feed(hub, gop(0))
    client = await Client(server.port).open()
    await client.play()
    for _ in range(6):
        await client.rtp()
    async with asyncio.timeout(3):
        assert await client.reader.read() == b""
    feed(hub, gop(1))
    client = await Client(server.port).open()
    await client.play()
    assert (await client.rtp())["payload"] == STAP


@pytest.mark.asyncio
async def test_stalled_client_is_dropped_without_blocking_others(served, monkeypatch):
    monkeypatch.setattr(rtsp, "_WRITE_TIMEOUT", 0.3)
    hub, server = served
    stalled = await Client(server.port).open()
    await stalled.play()
    healthy = await Client(server.port).open()
    await healthy.play()
    big = b"\x41" + b"\x55" * 60_000
    feed(hub, gop(0))
    for _ in range(6):
        await healthy.rtp()
    for i in range(400):
        hub.push(VideoPacket(big, 24000 + i, True))
        assert (await healthy.rtp())["payload"] == big
    async with asyncio.timeout(3):
        while len(server._clients) > 1:
            hub.push(VideoPacket(big, 30000, True))
            await healthy.rtp()
            await asyncio.sleep(0.02)


async def stalled_player(hub, server):
    """Play on a socket that is never read, and send more than the kernel buffers."""
    loop = asyncio.get_running_loop()
    sock = socket.socket()
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
    sock.setblocking(False)
    await loop.sock_connect(sock, ("127.0.0.1", server.port))
    url = f"rtsp://127.0.0.1:{server.port}/aiwit"
    setup = f"SETUP {url} RTSP/1.0\r\nCSeq: 1\r\nTransport: RTP/AVP/TCP;unicast\r\n\r\n"
    await loop.sock_sendall(sock, setup.encode())
    session = re.search(rb"Session: (\w+)", await loop.sock_recv(sock, 1000))[1].decode()
    play = f"PLAY {url} RTSP/1.0\r\nCSeq: 2\r\nSession: {session}\r\n\r\n"
    await loop.sock_sendall(sock, play.encode())
    feed(hub, gop(0))
    for _ in range(300):
        hub.push(VideoPacket(b"\x41" + b"\x55" * 60_000, 24000, True))
    await asyncio.sleep(0.2)
    teardown = f"TEARDOWN {url} RTSP/1.0\r\nCSeq: 3\r\nSession: {session}\r\n\r\n"
    return sock, teardown.encode()


@pytest.mark.parametrize("ending", ["none", "half-close", "teardown"])
@pytest.mark.asyncio
async def test_stop_does_not_wait_for_a_stalled_client(ending, monkeypatch):
    hub = VideoHub()
    server = RtspServer(hub, port=0)
    await server.start()
    sock, teardown = await stalled_player(hub, server)
    with sock:
        monkeypatch.setattr(rtsp, "_WRITE_TIMEOUT", 0.1)
        if ending == "half-close":
            sock.shutdown(socket.SHUT_WR)
        elif ending == "teardown":
            sock.sendall(teardown)
        await asyncio.sleep(0.15)
        async with asyncio.timeout(1):
            await server.stop()


@pytest.mark.asyncio
async def test_stalled_client_that_half_closed_is_dropped(served, monkeypatch):
    monkeypatch.setattr(rtsp, "_WRITE_TIMEOUT", 0.2)
    hub, server = served
    sock, _ = await stalled_player(hub, server)
    with sock:
        sock.shutdown(socket.SHUT_WR)
        async with asyncio.timeout(2):
            while server._clients:
                await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_stop_right_after_a_client_connects():
    server = RtspServer(VideoHub(), port=0)
    await server.start()
    client = await Client(server.port).open()
    async with asyncio.timeout(1):
        await server.stop()
    client.writer.close()


@pytest.mark.asyncio
async def test_number_of_clients_is_limited():
    server = RtspServer(VideoHub(), port=0)
    await server.start()
    clients = [await asyncio.open_connection("127.0.0.1", server.port) for _ in range(17)]
    try:
        with contextlib.suppress(ConnectionError):
            assert await asyncio.wait_for(clients[-1][0].read(), 2) == b""
        reader, writer = clients[0]
        writer.write(b"OPTIONS * RTSP/1.0\r\nCSeq: 1\r\n\r\n")
        assert b"200 OK" in await asyncio.wait_for(reader.readline(), 2)
    finally:
        for _, writer in clients:
            writer.close()
        await server.stop()


@pytest.mark.asyncio
async def test_clients_outside_the_network_are_refused(monkeypatch):
    monkeypatch.setattr(rtsp, "is_local_client", lambda host: False)
    server = RtspServer(VideoHub(), port=0)
    await server.start()
    reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
    try:
        with contextlib.suppress(ConnectionError):
            assert await asyncio.wait_for(reader.read(), 2) == b""
    finally:
        writer.close()
        await server.stop()


def sound(ms):
    return AudioPacket(b"\x21" + struct.pack(">I", ms), ms * 90 & 0xFFFFFFFF)


def shifted(packets, ticks):
    return [VideoPacket(p.payload, (p.timestamp + ticks) & 0xFFFFFFFF, p.marker) for p in packets]


@pytest_asyncio.fixture
async def with_audio():
    hub = VideoHub(idle_timeout=0.5)
    server = RtspServer(hub, host="127.0.0.1", port=0, describe_timeout=0.3, audio=True)
    await server.start()
    yield hub, server
    async with asyncio.timeout(3):
        await server.stop()


@pytest.mark.asyncio
async def test_audio_changes_neither_keyframes_nor_liveness(monkeypatch):
    hub = VideoHub(idle_timeout=0.1)
    waiting = hub.subscribe()
    hub.push_audio(sound(0))
    assert not hub.is_live and not hub.has_audio
    feed(hub, gop(0)[3:])
    hub.push_audio(sound(1))
    assert hub.has_audio and hub.last_keyframe is None
    feed(hub, gop(1)[:4])
    hub.push_audio(sound(200))
    feed(hub, gop(1)[4:])
    expected = [*gop(1)[:4], sound(200), *gop(1)[4:]]
    assert await take(waiting, 7) == expected
    assert await take(hub.subscribe(), 7) == expected
    at = hub.last_packet_at
    hub.push_audio(sound(400))
    assert hub.last_packet_at == at
    monkeypatch.setattr(rtsp, "_LIVE_WINDOW", 0)
    hub.push_audio(sound(500))
    async with asyncio.timeout(1):
        assert [p async for p in waiting] == [sound(400)]


@pytest.mark.asyncio
async def test_late_audio_does_not_overflow_the_queue():
    hub = VideoHub()
    feed(hub, gop(1))
    stream = hub.subscribe()
    await take(stream, 6)
    feed(hub, shifted(gop(1)[3:4], 90_000))
    hub.push_audio(sound(1))
    assert len(await take(stream, 2)) == 2


@pytest.mark.asyncio
async def test_describe_offers_audio_once_the_camera_sends_it(with_audio):
    hub, server = with_audio
    feed(hub, gop(0))
    client = await Client(server.port).open()
    pending = asyncio.create_task(client.request("DESCRIBE"))
    await asyncio.sleep(0.05)
    assert hub.viewer_count == 1 and not pending.done()
    hub.push_audio(sound(10))
    sdp = (await pending)[2]
    video, audio = sdp.split("m=audio 0 RTP/AVP 97\r\n")
    assert "a=control:trackID=0" in video
    assert "a=rtpmap:97 MPEG4-GENERIC/8000/1\r\n" in audio
    assert "mode=AAC-hbr;sizelength=13;indexlength=3;indexdeltalength=3;config=1588" in audio
    assert "a=control:trackID=1" in audio


@pytest.mark.asyncio
async def test_audio_track_does_not_exist_without_audio(served):
    hub, server = served
    feed(hub, gop(0))
    hub.push_audio(sound(10))
    client = await Client(server.port).open()
    assert "m=audio" not in (await client.request("DESCRIBE"))[2]
    assert (await client.request("SETUP", client.url + "/trackID=1"))[0] == 404


async def setup(client, track, transport="RTP/AVP/TCP;unicast"):
    status, headers, _ = await client.request(
        "SETUP", f"{client.url}/trackID={track}", Transport=transport
    )
    return status, headers


@pytest.mark.parametrize("start", [5000 * 90, 0xFFFFFFFF - 90_000])
@pytest.mark.asyncio
async def test_two_tracks_play_on_one_clock(with_audio, start):
    hub, server = with_audio
    early, first, second = (
        AudioPacket(b"\x21" * size, (start + ms * 90) & 0xFFFFFFFF)
        for size, ms in ((5, -50), (300, 78), (200, 78 + 128))
    )
    feed(hub, shifted(gop(0), start))
    for packet in (early, first):
        hub.push_audio(packet)
    client = await Client(server.port).open()
    ssrcs = []
    for track, pair in ((0, "0-1"), (1, "2-3")):
        status, headers = await setup(client, track)
        assert status == 200 and f"interleaved={pair}" in headers["Transport"]
        ssrcs.append(bytes.fromhex(headers["Transport"].split("ssrc=")[1]))
        client.session = headers["Session"].split(";")[0]
    status, headers, _ = await client.request("PLAY", Session=client.session)
    assert status == 200
    info = re.findall(r"url=(\S+?);seq=(\d+);rtptime=(\d+)", headers["RTP-Info"])
    assert [url for url, _, _ in info] == [f"{client.url}/trackID={i}" for i in (0, 1)]
    feed(hub, shifted(gop(1), start))
    hub.push_audio(second)

    reports, media = [], []
    while len(media) < 14:
        packet = await client.rtp()
        (reports if packet["channel"] % 2 else media).append(packet)
    assert [p["channel"] for p in reports] == [1, 3]
    sounds = [p for p in media if p["channel"] == 2]
    pictures = [p for p in media if p["channel"] == 0]
    assert [p["payload"] for p in pictures] == [p.payload for p in gop(0) + gop(1)]
    assert [p["payload"] for p in sounds] == [
        b"\0\x10" + struct.pack(">H", len(p.payload) << 3) + p.payload for p in (first, second)
    ]
    assert {(p["pt"], p["marker"], p["ssrc"]) for p in sounds} == {(97, 1, ssrcs[1])}
    assert {(p["pt"], p["ssrc"]) for p in pictures} == {(96, ssrcs[0])}
    for track, (_, seq, _) in zip((pictures, sounds), info):
        assert [p["seq"] for p in track] == [(int(seq) + i) & 0xFFFF for i in range(len(track))]
    assert pictures[0]["ts"] == int(info[0][2]) == start
    assert pictures[-1]["ts"] == (start + gop(1)[-1].timestamp) & 0xFFFFFFFF
    assert [p["ts"] - int(info[1][2]) for p in sounds] == [78 * 8, (78 + 128) * 8]


@pytest.mark.asyncio
async def test_reports_give_both_tracks_the_same_wall_time(with_audio):
    hub, server = with_audio
    client = await Client(server.port).open()
    for track in (0, 1):
        client.session = (await setup(client, track))[1]["Session"].split(";")[0]
    _, headers, _ = await client.request("PLAY", Session=client.session)
    assert "rtptime" not in headers["RTP-Info"]
    feed(hub, gop(0) + gop(20))
    reports = {1: [], 3: []}
    start = None
    while len(reports[3]) < 2:
        async with asyncio.timeout(3):
            head = await client.reader.readexactly(4)
            data = await client.reader.readexactly(int.from_bytes(head[2:], "big"))
        if head[1] % 2:
            assert len(data) % 4 == 0 and data[:2] == b"\x80\xc8" and data[28:30] == b"\x81\xca"
            assert b"\x01\x05aiwit\0" in data[32:]
            reports[head[1]].append(struct.unpack(">QI", data[8:20]))
        elif start is None:
            start = int.from_bytes(data[4:8], "big")
    assert reports[1][0][1] == start
    for (video_ntp, _), (audio_ntp, _) in zip(reports[1], reports[3]):
        assert video_ntp == audio_ntp
    seconds = (reports[1][1][0] - reports[1][0][0]) / 2**32
    assert seconds == pytest.approx((reports[1][1][1] - reports[1][0][1]) / 90_000, abs=1e-4)
    assert seconds == pytest.approx((reports[3][1][1] - reports[3][0][1]) / 8000, abs=1e-3)


@pytest.mark.asyncio
async def test_tracks_can_be_played_alone_but_not_on_the_same_channels(with_audio):
    hub, server = with_audio
    feed(hub, gop(0))
    hub.push_audio(sound(10))
    video = await Client(server.port).open()
    await video.play()
    assert {(await video.rtp())["channel"] for _ in range(6)} == {0}
    audio = await Client(server.port).open()
    _, headers = await setup(audio, 1, "RTP/AVP/TCP;unicast;interleaved=6-7")
    assert (await setup(audio, 0, "RTP/AVP/TCP;unicast;interleaved=7-8"))[0] == 461
    await audio.request("PLAY", Session=headers["Session"].split(";")[0])
    packet = await audio.rtp()
    assert (packet["channel"], packet["pt"]) == (6, 97)


def slices(start_ms, end_ms, start=0):
    """P slices every 100 ms."""
    return [
        VideoPacket(b"\x41\x9a", (start + ms * 90) & 0xFFFFFFFF, True)
        for ms in range(start_ms, end_ms, 100)
    ]


def drain(subscription):
    packets, subscription._queue = list(subscription._queue), type(subscription._queue)()
    return packets


@pytest.mark.parametrize("start", [0, 0xFFFFFFFF - 180_000])
@pytest.mark.asyncio
async def test_silence_fills_a_pause_of_the_sound(start):
    hub = VideoHub()
    early = hub.subscribe()
    feed(hub, shifted(gop(0), start))

    def frame(ms):
        return AudioPacket(b"\x21real", (start + ms * 90) & 0xFFFFFFFF)

    hub.push_audio(frame(0))
    feed(hub, slices(300, 600, start))
    assert len([p for p in drain(early) if isinstance(p, AudioPacket)]) == 1
    sounds = [frame(0)]
    for picture in slices(600, 7000, start):
        hub.push(picture)
        sounds += [p for p in drain(early) if isinstance(p, AudioPacket)]
        behind = rtsp._ticks_between(sounds[-1].timestamp, picture.timestamp)
        assert behind <= (500 + 128) * 90
    times = [rtsp._ticks_between(start, p.timestamp) for p in sounds]
    assert times == [i * 128 * 90 for i in range(len(times))]
    assert {p.payload for p in sounds[1:]} == {rtsp._SILENCE}
    covered = times[-1] // 90
    for ms in (covered - 60, covered + 100, covered + 228, covered + 350):
        hub.push_audio(frame(ms))
    assert drain(early) == [frame(covered + 228), frame(covered + 350)]
    late = drain(hub.subscribe())
    assert isinstance(late[0], VideoPacket)
    assert [p for p in late if isinstance(p, AudioPacket)] == [
        *sounds, frame(covered + 228), frame(covered + 350)
    ]


@pytest.mark.asyncio
async def test_silence_starts_with_the_next_session(monkeypatch):
    hub = VideoHub()
    feed(hub, [*gop(0), *slices(300, 3000)])
    assert not any(isinstance(p, AudioPacket) for p in drain(hub.subscribe()))
    hub.push_audio(sound(2900))
    monkeypatch.setattr(rtsp, "_LIVE_WINDOW", 0)
    start = 100_000 * 90
    hub.push(shifted(gop(0), start)[0])
    monkeypatch.setattr(rtsp, "_LIVE_WINDOW", 3)
    feed(hub, [*shifted(gop(0), start)[1:], *slices(300, 1000, start)])
    sounds = [p for p in drain(hub.subscribe()) if isinstance(p, AudioPacket)]
    assert [p.timestamp - start for p in sounds] == [i * 128 * 90 for i in range(4)]


@pytest.mark.asyncio
async def test_describe_waits_for_the_sound_only_until_it_is_known(with_audio, monkeypatch):
    hub, server = with_audio
    client = await Client(server.port).open()

    async def describe():
        started = time.monotonic()
        sdp = (await client.request("DESCRIBE"))[2]
        return "m=audio" in sdp, time.monotonic() - started

    def new_session(index):
        monkeypatch.setattr(rtsp, "_LIVE_WINDOW", 0)
        hub.push(gop(index)[0])
        monkeypatch.setattr(rtsp, "_LIVE_WINDOW", 3)
        feed(hub, gop(index)[1:])

    new_session(0)
    offered, duration = await describe()
    assert not offered and 1.4 < duration < 2
    for _ in range(2):
        offered, duration = await describe()
        assert not offered and duration < 0.5
        new_session(1)
    hub.push_audio(sound(10))
    for _ in range(2):
        offered, duration = await describe()
        assert offered and duration < 0.5
        new_session(50)


@pytest.mark.asyncio
async def test_describe_does_not_wait_in_a_session_without_sound(with_audio):
    hub, server = with_audio
    feed(hub, gop(0))
    client = await Client(server.port).open()
    hub.expect_audio(False)
    started = time.monotonic()
    assert "m=audio" not in (await client.request("DESCRIBE"))[2]
    assert time.monotonic() - started < 0.5
    hub.expect_audio(True)
    pending = asyncio.create_task(client.request("DESCRIBE"))
    await asyncio.sleep(0.1)
    assert not pending.done()
    hub.push_audio(sound(10))
    assert "m=audio" in (await pending)[2]


@pytest.mark.asyncio
async def test_reports_start_with_the_first_picture(with_audio, monkeypatch):
    hub, server = with_audio
    client = await Client(server.port).open()
    for track in (0, 1):
        client.session = (await setup(client, track))[1]["Session"].split(";")[0]
    await client.request("PLAY", Session=client.session)
    await asyncio.sleep(0.3)
    before = time.time()
    feed(hub, gop(0))
    head = await client.reader.readexactly(4)
    data = await client.reader.readexactly(int.from_bytes(head[2:], "big"))
    assert head[1] == 1
    ntp = int.from_bytes(data[8:16], "big") / 2**32 - 2_208_988_800
    assert before - 0.01 <= ntp <= time.time() + 0.01


def encoded_video(frames):
    """Return the NAL units of every picture, at 10 pictures per second."""
    codec = av.CodecContext.create("libx264", "w")
    codec.width, codec.height, codec.pix_fmt = 64, 64, "yuv420p"
    codec.time_base = Fraction(1, 10)
    codec.options = {"tune": "zerolatency", "g": "1000", "preset": "ultrafast"}
    units = []
    for index in range(frames):
        picture = av.VideoFrame.from_ndarray(np.zeros((96, 64), np.uint8), format="yuv420p")
        picture.pts = index
        units += [bytes(p) for p in codec.encode(picture)]
    return [[nal for nal in re.split(b"\0\0\0?\1", unit) if nal] for unit in units]


def encoded_tone(frames):
    codec = av.CodecContext.create("aac", "w")
    codec.sample_rate, codec.layout, codec.format = 8000, "mono", "fltp"
    codec.time_base = Fraction(1, 8000)
    units = []
    for index in range(frames):
        at = np.arange(index * 1024, (index + 1) * 1024) / 8000
        tone = av.AudioFrame.from_ndarray(
            (np.sin(2 * np.pi * 440 * at) / 2).astype(np.float32)[None], format="fltp", layout="mono"
        )
        tone.sample_rate, tone.pts = 8000, index * 1024
        units += [bytes(p) for p in codec.encode(tone)]
    return units


def play(url):
    """Decode a stream; return the picture times and the (time, loudness) of the sound."""
    pictures, sounds = [], []
    with av.open(url, options={"rtsp_transport": "tcp"}, timeout=10) as container:
        video, audio = container.streams.video[0], container.streams.audio[0]
        assert (audio.codec_context.name, audio.codec_context.sample_rate) == ("aac", 8000)
        for packet in container.demux(video, audio):
            for frame in packet.decode():
                if packet.stream is video:
                    pictures.append(frame.time)
                else:
                    sounds.append((frame.time, float(np.abs(frame.to_ndarray()).max())))
    return pictures, sounds


@pytest.mark.asyncio
async def test_ffmpeg_decodes_both_tracks_across_a_pause(with_audio):
    hub, server = with_audio
    events = []
    for index, nals in enumerate(encoded_video(80)):
        events += [(index * 100, 0, nal, nal is nals[-1]) for nal in nals]
    for index, payload in enumerate(encoded_tone(62)):
        if not 2000 < index * 128 < 5000:
            events.append((index * 128, 1, payload, True))
    player = None
    for ms, is_audio, payload, marker in sorted(events, key=lambda event: event[:2]):
        if is_audio:
            hub.push_audio(AudioPacket(payload, ms * 90))
        else:
            hub.push(VideoPacket(payload, ms * 90, marker))
        await asyncio.sleep(0.005)
        if player is None and ms >= 300:
            player = asyncio.create_task(
                asyncio.to_thread(play, f"rtsp://127.0.0.1:{server.port}/aiwit")
            )
    async with asyncio.timeout(15):
        pictures, sounds = await player
    assert len(pictures) >= 78
    times = [at for at, _ in sounds]
    assert max(b - a for a, b in zip(times, times[1:])) < 0.3
    assert max(level for at, level in sounds if 0.5 < at < 1.8) > 0.3
    assert max(level for at, level in sounds if 2.5 < at < 4.5) < 0.01
    assert max(level for at, level in sounds if 5.5 < at < 7) > 0.3
