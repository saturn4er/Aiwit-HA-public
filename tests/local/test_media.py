import asyncio
import json
import random
import struct

import pytest
import pytest_asyncio
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from local import media as media_module
from local.media import AudioPacket, KcpReceiver, MediaReceiver, RecordDecoder, VideoTimeline

PK = b"0123456789abcdef"
CONV = 0x444D04FE
SEGMENT = struct.Struct("<IBBHIIII")

SPS = bytes.fromhex("6742001f95a814016e40")
PPS = bytes.fromhex("68ce3c80")
STAP = b"\x78" + b"".join(len(n).to_bytes(2, "big") + n for n in (SPS, PPS))
IDR = b"\x65\x88" + b"\x11" * 30
SLICE = b"\x41\x9a" + b"\x22" * 30


def push(sn, body, ts=0, frg=0, conv=CONV):
    return SEGMENT.pack(conv, 81, frg, 64, ts, sn, 0, len(body)) + body


AAC = b"\x21\x10" + b"\x05" * 50


def adts(data=AAC, head=0xFFF16C40, blocks=0):
    size = len(data) + 7
    header = head << 24 | size << 13 | 0x7FF << 2 | blocks
    return header.to_bytes(7, "big") + data


def record(ts, payload, seq=0, pk=PK, length=None, pad=b"\0", mark=0xE0):
    plain = payload + pad * (-len(payload) % 16)
    encryptor = Cipher(algorithms.AES(pk), modes.CBC(pk)).encryptor()
    body = encryptor.update(plain) + encryptor.finalize()
    header = struct.pack(">BBHI", 0x80, mark, seq & 0xFFFF, ts)
    return header + struct.pack("<I", len(payload) if length is None else length) + body


def parse(reply):
    return [SEGMENT.unpack_from(reply, i) for i in range(0, len(reply), SEGMENT.size)]


class Sender(asyncio.DatagramProtocol):
    """KCP sender with the camera's 64-segment window, packet loss and reordering."""

    def __init__(self, bodies, *, loss=0.0, reorder=False, clock=0):
        self.loss = loss
        self.reorder = reorder
        self.random = random.Random(1)
        self.restart(bodies, clock)

    def restart(self, bodies, clock):
        self.bodies = bodies
        self.clock = clock
        self.unacked = set(range(len(bodies)))
        self.sent = set()

    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data, addr):
        if self.random.random() < self.loss:
            return
        assert len(data) % SEGMENT.size == 0
        for conv, cmd, frg, wnd, ts, sn, una, size in parse(data):
            if (conv, cmd, frg, size) != (CONV, 82, 0, 0) or not 0 < wnd <= 256:
                continue
            if (ts, sn) not in self.sent:
                continue
            self.unacked.discard(sn)
            self.unacked -= set(range(una))

    async def run(self, timeout=10):
        async with asyncio.timeout(timeout):
            while self.unacked:
                first = min(self.unacked)
                window = [sn for sn in range(first, first + 64) if sn in self.unacked]
                if self.reorder:
                    self.random.shuffle(window)
                for sn in window:
                    self.sent.add((self.clock, sn))
                    if self.random.random() >= self.loss:
                        self.transport.sendto(push(sn, self.bodies[sn], self.clock))
                self.clock += 10
                await asyncio.sleep(0.01)


async def connect(port, protocol):
    loop = asyncio.get_running_loop()
    _, protocol = await loop.create_datagram_endpoint(
        lambda: protocol, remote_addr=("127.0.0.1", port)
    )
    return protocol


@pytest_asyncio.fixture
async def receiver():
    packets = []
    media = MediaReceiver(
        pk=PK, on_video=packets.append, host="127.0.0.1", video_port=0, audio_port=0, speak_port=0
    )
    await media.start()
    media.packets = packets
    yield media
    await media.stop()


def session_bodies(frames, start_ms=6236):
    bodies = [record(start_ms, STAP)]
    for i in range(frames):
        payload = IDR if i == 0 else SLICE + struct.pack(">H", i)
        bodies.append(record(start_ms + i * 67, payload, i + 1))
    return bodies


def test_ack_echoes_segment_and_advances_una():
    kcp = KcpReceiver()
    reply, messages = kcp.feed(push(0, b"a", ts=7) + push(1, b"b", ts=8), 0)
    assert parse(reply) == [(CONV, 82, 0, 256, 7, 0, 2, 0), (CONV, 82, 0, 256, 8, 1, 2, 0)]
    assert messages == [(b"a", False), (b"b", False)]


def test_duplicates_are_acked_but_delivered_once():
    kcp = KcpReceiver()
    kcp.feed(push(0, b"a"), 0)
    reply, messages = kcp.feed(push(0, b"a", ts=50), 0)
    assert parse(reply)[0][4:7] == (50, 0, 1)
    assert messages == []


def test_reordered_segments_are_delivered_in_order():
    kcp = KcpReceiver()
    kcp.feed(push(0, b"a"), 0)
    reply, messages = kcp.feed(push(2, b"c"), 0)
    assert messages == []
    assert parse(reply)[0][3] == 255 and parse(reply)[0][5:7] == (2, 1)
    assert kcp.feed(push(1, b"b"), 0)[1] == [(b"b", False), (b"c", False)]


def test_fragmented_message_is_reassembled():
    kcp = KcpReceiver()
    assert kcp.feed(push(0, b"ab", frg=1), 0)[1] == []
    assert kcp.feed(push(1, b"cd", frg=0), 0)[1] == [(b"abcd", False)]


def test_persistent_gap_is_skipped_and_flagged():
    kcp = KcpReceiver()
    kcp.feed(push(0, b"a"), 0)
    assert kcp.feed(push(2, b"c"), 0)[1] == []
    reply, messages = kcp.feed(push(3, b"d"), 1.5)
    assert messages == [(b"c", True), (b"d", False)]
    assert parse(reply)[0][6] == 4


def test_join_in_the_middle_of_a_connection():
    kcp = KcpReceiver()
    assert kcp.feed(push(5000, b"x"), 0)[1] == []
    assert kcp.feed(push(5001, b"y"), 1.5)[1] == [(b"x", True), (b"y", False)]


def test_window_probe_is_answered():
    kcp = KcpReceiver()
    kcp.feed(push(0, b"a"), 0)
    reply, _ = kcp.feed(SEGMENT.pack(CONV, 83, 0, 64, 0, 0, 0, 0), 0)
    assert parse(reply) == [(CONV, 84, 0, 256, 0, 0, 1, 0)]


def test_restart_is_detected_by_clock_with_identical_first_segment():
    kcp = KcpReceiver()
    kcp.feed(push(0, b"a", ts=8000), 0)
    kcp.feed(push(1, b"b", ts=38000), 0)
    generation = kcp.generation
    reply, messages = kcp.feed(push(0, b"a", ts=8000), 0)
    assert messages == [(b"a", False)]
    assert parse(reply)[0][6] == 1
    assert kcp.generation == generation + 1


def test_restart_is_detected_by_different_first_segment():
    kcp = KcpReceiver()
    kcp.feed(push(0, b"a", ts=8000) + push(1, b"b", ts=8000), 0)
    assert kcp.feed(push(0, b"z", ts=8100), 0)[1] == [(b"z", False)]


def test_late_retransmit_of_the_first_segment_is_not_a_restart():
    kcp = KcpReceiver()
    kcp.feed(push(0, b"a", ts=8000) + push(1, b"b", ts=8600), 0)
    generation = kcp.generation
    for ts in (8100, 38000):
        assert kcp.feed(push(0, b"a", ts=ts), 0)[1] == []
    assert kcp.generation == generation


@pytest.mark.parametrize(
    ("previous", "first"), [(10, 1), (10, 9), (60, 5), (100, 63), (1000, 1), (1000, 63)]
)
def test_restart_is_detected_without_the_first_segments(previous, first):
    kcp = KcpReceiver()
    for sn in range(previous):
        kcp.feed(push(sn, b"old%d" % sn, ts=8000 + sn * 10), 0)
    generation = kcp.generation
    clock = 8000 + previous * 10 + 500
    messages = []
    for sn in [*range(first, 64), *range(first)]:
        reply, done = kcp.feed(push(sn, b"new%d" % sn, ts=clock + sn), 0)
        assert parse(reply)[0][5] == sn
        messages += done
    assert kcp.generation == generation + 1
    assert messages == [(b"new%d" % sn, False) for sn in range(64)]


def test_restart_with_identical_first_segment_and_rising_clock():
    kcp = KcpReceiver()
    for sn in range(100):
        kcp.feed(push(sn, b"%d" % sn, ts=8000 + sn * 10), 0)
    assert kcp.feed(push(0, b"0", ts=9500), 0)[1] == [(b"0", False)]


@pytest.mark.parametrize("received", [1, 40, 64, 100, 1000])
def test_retransmissions_are_not_a_restart(received):
    kcp = KcpReceiver()
    for sn in range(received):
        kcp.feed(push(sn, b"%d" % sn, ts=8000 + sn * 10), 0)
    generation = kcp.generation
    for delay in (100, 60_000):
        for sn in range(max(0, received - 64), received):
            ts = 8000 + received * 10 + delay
            assert kcp.feed(push(sn, b"%d" % sn, ts=ts), delay / 1000)[1] == []
    for sn in range(received):
        ts = kcp._clock - 900
        assert kcp.feed(push(sn, b"%d" % sn, ts=ts), 60)[1] == []
    assert kcp.generation == generation
    assert kcp.feed(push(received, b"next", ts=kcp._clock), 60)[1] == [(b"next", False)]


def test_segment_outside_window_is_not_acked():
    kcp = KcpReceiver()
    kcp.feed(push(0, b"a"), 0)
    assert kcp.feed(push(0xFFFFFFF0, b"x"), 0) == (b"", [])


@pytest.mark.asyncio
async def test_key_arrives_with_the_session(receiver, caplog):
    source = KcpReceiver()
    receiver.set_key(b"fedcba9876543210")
    bodies = [record(0, STAP), record(0, IDR, 1)]
    for body in bodies:
        receiver._handle_video(source, body, False, 0.0)
    assert receiver.packets == []
    assert caplog.text.count("cannot be decrypted") == 1
    receiver.set_key(PK)
    for body in bodies:
        receiver._handle_video(source, body, False, 0.0)
    assert receiver.packets
    assert PK.decode() not in caplog.text



@pytest.mark.parametrize("tail", [b"", b"\0", b"\0" * 5])
def test_payload_keeps_trailing_zeros(tail):
    payload = b"\x41\x9a\x01" + tail
    assert RecordDecoder(PK).decode(record(99, payload)) == (99, payload)


def test_payload_filling_the_last_block():
    payload = b"\x41" * 32
    assert RecordDecoder(PK).decode(record(1, payload)) == (1, payload)


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"\x80\xe0" + b"\0" * 10,
        record(1, SLICE)[:-1],
        b"\x80\xe1" + record(1, SLICE)[2:],
        record(1, SLICE, length=0),
        record(1, SLICE, length=4000),
        record(1, b"\x41\x01", pad=b"\x07"),
        record(1, SLICE[:20], pk=b"fedcba9876543210"),
        record(1, b"\x7c\x85"),
    ],
)
def test_invalid_records_are_rejected(data):
    assert RecordDecoder(PK).decode(data) is None


@pytest.mark.parametrize("tail", [b"", b"\0" * 5])
def test_audio_record(tail):
    data = record(826, adts(AAC + tail), mark=0xE1)
    assert RecordDecoder(PK).decode_audio(data) == (826, AAC + tail)
    assert RecordDecoder(PK).decode(data) is None


@pytest.mark.parametrize(
    "data",
    [
        record(1, adts()),
        record(1, adts(), mark=0xE1, pk=b"fedcba9876543210"),
        record(1, adts()[:-1], mark=0xE1),
        record(1, adts(b""), mark=0xE1),
        record(1, adts(head=0xFFF06C40), mark=0xE1),  # CRC
        record(1, adts(head=0xFFF12C40), mark=0xE1),  # not LC
        record(1, adts(head=0xFFF16040), mark=0xE1),  # 16 kHz
        record(1, adts(head=0xFFF16C80), mark=0xE1),  # stereo
        record(1, adts(blocks=1), mark=0xE1),
        record(1, b"\xff\xf1", mark=0xE1),
    ],
)
def test_invalid_audio_records_are_rejected(data):
    assert RecordDecoder(PK).decode_audio(data) is None


def audio_stamp(timeline, timestamp_ms):
    packet = timeline.place_audio(timestamp_ms, AAC)
    return packet and packet.timestamp


def test_audio_is_aligned_with_the_video():
    timeline = VideoTimeline()
    assert audio_stamp(timeline, 698) is None
    timeline.push(804, IDR, 0.0)
    assert audio_stamp(timeline, 698) is None
    assert timeline.place_audio(826, AAC) == AudioPacket(AAC, 22 * 90)
    assert audio_stamp(timeline, 826) is None
    assert audio_stamp(timeline, 954) == 150 * 90
    assert timeline.push(954, SLICE, 0.15)[0].timestamp == 150 * 90


def test_audio_goes_on_while_the_video_waits_for_a_keyframe():
    timeline = VideoTimeline()
    timeline.push(0, IDR, 0.0)
    timeline.resync()
    for ms in range(1000, 20_000, 1000):
        assert timeline.push(ms, SLICE, ms / 1000) == []
        assert audio_stamp(timeline, ms + 50) == (ms + 50) * 90
    assert timeline.push(20_000, IDR, 20.0)[0].timestamp == 20_000 * 90


def test_audio_follows_the_video_into_a_new_session():
    timeline = VideoTimeline()
    timeline.push(804, IDR, 0.0)
    last = timeline.push(9000, SLICE, 8.196)[0].timestamp
    assert audio_stamp(timeline, 9050) == last + 50 * 90
    assert audio_stamp(timeline, 698) is None
    timeline.restart()
    assert audio_stamp(timeline, 826) is None
    first = timeline.push(804, IDR, 18.196)[0].timestamp
    assert first - last == 10_000 * 90
    assert audio_stamp(timeline, 9178) is None
    assert audio_stamp(timeline, 826) == first + 22 * 90


def test_audio_follows_a_jump_of_the_clock():
    timeline = VideoTimeline()
    timeline.push(0, IDR, 0.0)
    timeline.resync()
    assert timeline.push(60_000, SLICE, 1.0) == []
    assert audio_stamp(timeline, 60_010) is None
    first = timeline.push(60_067, IDR, 1.0)[0].timestamp
    assert first == 1000 * 90
    assert audio_stamp(timeline, 60_100) == first + 33 * 90


def test_pk_must_be_16_bytes():
    with pytest.raises(ValueError):
        RecordDecoder(b"short")


def test_timestamps_are_converted_to_90khz_and_marker_closes_the_unit():
    timeline = VideoTimeline()
    fragments = [b"\x7c\x85a", b"\x7c\x05b", b"\x7c\x45c"]
    packets = [q for p in (STAP, *fragments) for q in timeline.push(6236, p, 0.0)]
    packets += timeline.push(6303, SLICE, 0.067)
    assert [p.marker for p in packets] == [False, False, False, True, True]
    assert [p.timestamp for p in packets] == [0, 0, 0, 0, 67 * 90]


def test_stream_starts_and_resumes_at_a_keyframe():
    timeline = VideoTimeline()
    assert timeline.push(0, SLICE, 0.0) == []
    assert len(timeline.push(67, IDR, 0.0)) == 1
    timeline.resync()
    assert timeline.push(134, SLICE, 0.0) == []
    assert timeline.push(201, STAP, 0.0) == []
    assert [p.payload for p in timeline.push(201, IDR, 0.0)] == [STAP, IDR]


def test_access_unit_cut_by_loss_is_not_delivered():
    timeline = VideoTimeline()
    assert timeline.push(0, STAP, 0.0) == []
    assert timeline.push(0, b"\x7c\x85a", 0.0) == []
    timeline.resync()
    assert [p.payload for p in timeline.push(67, IDR, 0.0)] == [IDR]


def test_new_session_continues_the_timeline():
    timeline = VideoTimeline()
    timeline.push(6236, IDR, 0.0)
    last = timeline.push(9102, SLICE, 2.866)[0]
    timeline.restart()
    first = timeline.push(6236, IDR, 12.866)[0]
    assert first.timestamp - last.timestamp == 10_000 * 90


def test_equal_source_timestamps_stay_strictly_increasing():
    timeline = VideoTimeline()
    stamps = [timeline.push(6236, IDR, 0.0)[0].timestamp for _ in range(3)]
    assert stamps == sorted(set(stamps))


@pytest.mark.asyncio
async def test_stream_runs_past_the_sender_window(receiver):
    bodies = session_bodies(300)
    sender = await connect(receiver.ports[0], Sender(bodies))
    await sender.run()
    assert len(receiver.packets) == len(bodies)


@pytest.mark.asyncio
async def test_stream_survives_loss_and_reordering(receiver):
    frames = 300
    sender = Sender(session_bodies(frames), loss=0.2, reorder=True)
    await connect(receiver.ports[0], sender)
    await sender.run()
    slices = [SLICE + struct.pack(">H", i) for i in range(1, frames)]
    assert [p.payload for p in receiver.packets] == [STAP, IDR, *slices]


@pytest.mark.parametrize("field", ["ts", "sn", "una"])
@pytest.mark.asyncio
async def test_sender_stalls_on_wrong_acks(receiver, monkeypatch, field):
    reply = KcpReceiver._reply

    def broken(self, acks, probed):
        out = bytearray()
        for conv, cmd, frg, wnd, ts, sn, una, size in parse(reply(self, acks, probed)):
            ts += field == "ts"
            sn = sn + 1000 if field == "sn" else sn
            una = una + 200 if field == "una" else una
            out += SEGMENT.pack(conv, cmd, frg, wnd, ts, sn, una, size)
        return bytes(out)

    monkeypatch.setattr(KcpReceiver, "_reply", broken)
    sender = await connect(receiver.ports[0], Sender(session_bodies(300)))
    try:
        await sender.run(timeout=1)
    except TimeoutError:
        pass
    assert len(receiver.packets) < 301


@pytest.mark.asyncio
async def test_speak_port_answers_json():
    media = MediaReceiver(
        pk=PK, on_video=print, host="127.0.0.1", video_port=0, audio_port=0, speak_port=0
    )
    await media.start()
    port = media.ports[2]
    replies = asyncio.Queue()

    class Camera(asyncio.DatagramProtocol):
        def connection_made(self, transport):
            self.transport = transport

        def datagram_received(self, data, addr):
            replies.put_nowait(json.loads(data))

    camera = await connect(port, Camera())
    for data in (
        b"{",
        b"{" * 5000,
        b'{"cmd":[]}',
        b'{"cmd": "sync", "from": 3, "peer": "APP", "kcp":1}',
        b'{"cmd": "listener-heartbeat","cloud":1}',
    ):
        camera.transport.sendto(data)
    async with asyncio.timeout(2):
        assert await replies.get() == {"cmd": "sync", "err_on": 0, "speak_port": port}
        assert await replies.get() == {
            "clients_cnt": 1,
            "cmd": "listener-heartbeat",
            "err_on": 0,
            "packet_loss": 0.0,
            "relay_enable": 1,
            "video_recv_rate": 154.0,
        }
    await media.stop()


@pytest.mark.asyncio
async def test_clients_outside_the_local_network_get_nothing(receiver, monkeypatch):
    monkeypatch.setattr(media_module, "is_local_client", lambda host: False)
    replies = []

    class Stranger(asyncio.DatagramProtocol):
        def connection_made(self, transport):
            self.transport = transport

        def datagram_received(self, data, addr):
            replies.append(data)

    for port in receiver.ports:
        stranger = await connect(port, Stranger())
        stranger.transport.sendto(push(0, record(1, IDR)))
        stranger.transport.sendto(b'{"cmd":"sync"}')
    await asyncio.sleep(0.1)
    assert replies == [] and receiver.packets == []


@pytest.mark.asyncio
async def test_audio_is_acknowledged(receiver):
    sender = await connect(receiver.ports[1], Sender([b"\x80\xe1" + b"\0" * 26] * 200))
    await sender.run()
    assert receiver.packets == []


@pytest.mark.asyncio
async def test_audio_and_video_are_delivered_on_one_timeline():
    packets, sounds = [], []
    media = MediaReceiver(
        pk=PK,
        on_video=packets.append,
        on_audio=sounds.append,
        host="127.0.0.1",
        video_port=0,
        audio_port=0,
        speak_port=0,
    )
    await media.start()
    for start in (6236, 800):
        video = await connect(media.ports[0], Sender(session_bodies(10, start)))
        await video.run()
        bodies = [record(start + i * 128, adts(), i, mark=0xE1) for i in range(5)]
        audio = await connect(media.ports[1], Sender([*bodies, b"noise"], loss=0.2))
        await audio.run()
    await media.stop()
    assert [p.payload for p in sounds] == [AAC] * 10
    starts = [p.timestamp for p in packets if p.payload == IDR]
    assert [p.timestamp for p in sounds] == [
        start + i * 128 * 90 for start in starts for i in range(5)
    ]


@pytest.mark.asyncio
async def test_sessions_from_one_and_from_another_port(receiver):
    video = receiver.ports[0]
    first = await connect(video, Sender(session_bodies(5), clock=8000))
    await first.run()
    first.restart(session_bodies(5), 1000)
    await first.run()
    second = await connect(video, Sender(session_bodies(5), clock=8000))
    await second.run()
    assert len(receiver.packets) == 18
    stamps = [p.timestamp for p in receiver.packets if p.marker]
    assert stamps == sorted(set(stamps))


@pytest.mark.asyncio
async def test_superseded_connection_is_acked_but_not_delivered(receiver):
    video = receiver.ports[0]
    old = await connect(video, Sender(session_bodies(5)))
    await old.run()
    new = await connect(video, Sender(session_bodies(5)))
    await new.run()
    old.bodies = session_bodies(20)
    old.unacked = set(range(6, 21))
    await old.run()
    assert len(receiver.packets) == 12


@pytest.mark.asyncio
async def test_garbage_does_not_stop_the_listener(receiver):
    generator = random.Random(2)
    sender = await connect(receiver.ports[0], Sender(session_bodies(5)))
    loop = asyncio.get_running_loop()
    noise_transport, _ = await loop.create_datagram_endpoint(
        asyncio.DatagramProtocol, remote_addr=("127.0.0.1", receiver.ports[0])
    )
    for size in range(200):
        data = bytearray(generator.randbytes(size))
        if size > 24:
            data[4] = 81 + size % 4
            data[20:24] = struct.pack("<I", size - 24 if size % 3 else 60000)
        noise_transport.sendto(bytes(data))
    await sender.run()
    noise_transport.close()
    assert len(receiver.packets) == 6


@pytest.mark.asyncio
async def test_failing_consumer_does_not_stop_the_listener():
    calls = []

    def consume(packet):
        calls.append(packet)
        raise RuntimeError("boom")

    media = MediaReceiver(
        pk=PK, on_video=consume, host="127.0.0.1", video_port=0, audio_port=0, speak_port=0
    )
    await media.start()
    sender = await connect(media.ports[0], Sender(session_bodies(5)))
    await sender.run()
    await media.stop()
    assert calls[-1].payload == SLICE + struct.pack(">H", 4)


@pytest.mark.asyncio
async def test_busy_port_raises_and_releases_the_others(receiver):
    busy = receiver.ports[1]
    media = MediaReceiver(
        pk=PK, on_video=print, host="127.0.0.1", video_port=0, audio_port=busy, speak_port=0
    )
    with pytest.raises(OSError):
        await media.start()
    assert media.ports == ()


@pytest.mark.asyncio
async def test_invalid_records_between_valid_ones_are_reported_once(receiver, caplog):
    source = KcpReceiver()
    receiver.set_key(PK)
    for number in range(3):
        receiver._handle_video(source, b"bad", False, 0.0)
        receiver._handle_video(source, record(number, IDR, number), False, 0.0)
    assert caplog.text.count("cannot be decrypted") == 1


@pytest.mark.parametrize("kind", [97, 101, 102, 103, 105, 107])
@pytest.mark.asyncio
async def test_unsupported_sound_is_reported_once(receiver, caplog, kind):
    source = KcpReceiver()
    receiver._on_audio = lambda packet: None
    receiver.set_key(PK)
    unknown = bytearray(record(0, b"G.711 sound"))
    unknown[1] = kind
    receiver._handle_audio(source, bytes(unknown), False, 0.0)
    assert "unsupported format" not in caplog.text
    receiver._handle_video(source, record(0, IDR), False, 0.0)
    for _ in range(3):
        receiver._handle_audio(source, b"noise", False, 0.0)
        receiver._handle_audio(source, bytes(unknown), False, 0.0)
    assert caplog.text.count("unsupported format") == 1
    assert f"payload type {kind})" in caplog.text


def test_only_other_audio_is_unknown():
    decoder = RecordDecoder(PK)
    assert decoder.unknown_audio_type(record(0, adts(), mark=0xE1)) is None
    assert decoder.unknown_audio_type(record(0, b"text", mark=0x80 | 95)) is None
    assert decoder.unknown_audio_type(record(0, b"damaged", mark=101, length=90)) is None
    assert decoder.unknown_audio_type(b"") is None


@pytest.fixture
def sounds(receiver):
    """Timestamps of the sound, with a short first session that has some."""
    found = []
    receiver._on_audio = lambda packet: found.append(packet.timestamp // 90)
    receiver.set_key(PK)
    return found


def hear(receiver, source, start, count, now):
    for number in range(count):
        data = record(start + number * 128, adts(), mark=0xE1)
        receiver._handle_audio(source, data, False, now)


def test_late_sound_of_the_previous_session_is_dropped(receiver, sounds):
    old, new = KcpReceiver(), KcpReceiver()
    receiver._handle_video(KcpReceiver(), record(804, IDR), False, 100.0)
    hear(receiver, old, 826, 1, 100.0)
    receiver._handle_video(KcpReceiver(), record(804, IDR), False, 110.0)
    hear(receiver, old, 3700, 1, 110.1)
    hear(receiver, new, 826, 5, 110.2)
    hear(receiver, old, 3700, 1, 110.3)
    assert sounds == [22, *(10_022 + i * 128 for i in range(5))]


def test_sound_can_change_its_connection_after_a_silence(receiver, sounds):
    first, second = KcpReceiver(), KcpReceiver()
    video = KcpReceiver()
    receiver._handle_video(video, record(800, IDR), False, 100.0)
    hear(receiver, first, 800, 1, 100.0)
    hear(receiver, second, 928, 1, 101.0)
    receiver._handle_video(video, record(4800, SLICE), False, 104.0)
    hear(receiver, second, 4800, 1, 104.0)
    assert sounds == [0, 4000]


def test_sound_goes_on_when_only_the_video_reconnects(receiver, sounds):
    source = KcpReceiver()
    receiver._handle_video(KcpReceiver(), record(800, IDR), False, 100.0)
    hear(receiver, source, 800, 1, 100.0)
    video = KcpReceiver()
    receiver._handle_video(video, record(5800, IDR), False, 105.0)
    hear(receiver, source, 5800, 1, 105.0)
    receiver._handle_video(video, record(8900, SLICE), False, 108.1)
    hear(receiver, source, 8900, 1, 108.1)
    assert sounds == [0, 8100]
