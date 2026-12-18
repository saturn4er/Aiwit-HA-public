import asyncio
import base64
import inspect
import re
import socket

import pytest
import pytest_asyncio

from local import rtsp
from local.media import VideoPacket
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
    assert headers["RTP-Info"].endswith(f"seq={first}")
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
