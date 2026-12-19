import asyncio
import json
import re
import socket
import struct
from unittest.mock import AsyncMock, Mock

import pytest
from datetime import datetime, timezone
from local import clients, control
from local.oss import OSS_INFO, OSS_PK
from local.control import ControlServer, JsonSplitter, ServerConfig, media_key

UID = "EKDB_00000000-0000-0000-0000-000000000000"
OTHER_UID = "EKDB_11111111-1111-1111-1111-111111111111"
PK = "0123456789abcdef"
IP = "192.168.7.7"
REGISTER = {
    "what": 131073,
    "mac": "020000000001",
    "uid": UID,
    "state": 1,
    "mode": 2,
    "category": "DBV5",
    "firmware": 355,
    "wakeup_type": "RING",
    "k": "0" * 33,
}
PROPERTIES = {"PIR": 3, "ring_volume": 56, "firmware_ver": "3.5.5", "rssi": -59}


def free_ports(count):
    """Pick ports that are free for both UDP and TCP."""
    ports, held = [], []
    try:
        while len(ports) < count:
            udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            tcp = socket.socket()
            held += [udp, tcp]
            udp.bind(("127.0.0.1", 0))
            try:
                tcp.bind(udp.getsockname())
            except OSError:
                continue
            ports.append(udp.getsockname()[1])
        return ports
    finally:
        for sock in held:
            sock.close()


class Cmd:
    """Camera side of the command channel."""

    def __init__(self, reader, writer):
        self.reader, self.writer = reader, writer

    def send(self, *messages):
        self.writer.write(b"".join(json.dumps(m).encode() for m in messages))

    async def recv(self):
        line = await asyncio.wait_for(self.reader.readline(), 2)
        assert line.endswith(b"\n")
        return json.loads(line)

    async def register(self, **changes):
        self.send({**REGISTER, **changes})
        return [await self.recv() for _ in range(3)]


class Datagrams(asyncio.DatagramProtocol):
    def __init__(self):
        self.received = asyncio.Queue()

    def datagram_received(self, data, addr):
        self.received.put_nowait(data)

    async def recv(self, timeout=2):
        return await asyncio.wait_for(self.received.get(), timeout)


class Env:
    def __init__(self, uploads=False, **options):
        ports = free_ports(6)
        self.config = ServerConfig(
            advertise_ip=IP,
            http_port=ports[0],
            cmd_port=ports[1],
            udp_port=ports[2],
            p2p_port=ports[3],
            stun_port=ports[5],
            p2p_enc_port=ports[4],
            video_port=40001,
            audio_port=40002,
            speak_port=40003,
        )
        self.hellos, self.properties, self.gone, self.keys = [], [], [], []
        self.server = ControlServer(
            self.config,
            **{
                "on_hello": self.hellos.append,
                "on_key": self.keys.append,
                "on_properties": lambda uid, values: self.properties.append(
                    (uid, values)
                ),
                "on_disconnect": self.gone.append,
                "host": "127.0.0.1",
                **options,
            },
        )
        self.server.uploads = uploads
        self.transports = []

    async def __aenter__(self):
        await self.server.start()
        return self

    async def __aexit__(self, *exc):
        for transport in self.transports:
            transport.close()
        await self.server.stop()

    async def cmd(self, ip="127.0.0.1"):
        reader, writer = await asyncio.open_connection(
            "127.0.0.1", self.config.cmd_port, local_addr=(ip, 0)
        )
        self.transports.append(writer)
        return Cmd(reader, writer)

    async def udp(self, port, ip="127.0.0.1"):
        loop = asyncio.get_running_loop()
        transport, protocol = await loop.create_datagram_endpoint(
            Datagrams, remote_addr=("127.0.0.1", port), local_addr=(ip, 0)
        )
        self.transports.append(transport)
        return transport, protocol

    async def http(self, *requests):
        reader, writer = await asyncio.open_connection(
            "127.0.0.1", self.config.http_port
        )
        replies = []
        for request in requests:
            writer.write(request)
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 2)
            assert head.startswith(b"HTTP/1.1 200 ")
            size = int(head.lower().split(b"content-length:")[1].split(b"\r\n")[0])
            replies.append(json.loads(await reader.readexactly(size)))
        writer.close()
        return replies


async def until(condition):
    async with asyncio.timeout(2):
        while not condition():
            await asyncio.sleep(0.005)


def get(path):
    return f"GET {path} HTTP/1.1\r\nHost: api.gdxp.com:8100\r\n\r\n".encode()


def addresses(value, key=""):
    if isinstance(value, dict):
        for name, item in value.items():
            yield from addresses(item, name)
    elif isinstance(value, list):
        for item in value:
            yield from addresses(item, key)
    elif key == "ip" or key.startswith("push_servers"):
        yield value


@pytest.mark.asyncio
async def test_device_check_points_everything_at_us():
    async with Env() as env:
        (reply,) = await env.http(get(f"/device_check/{UID}"))
        content, config = reply["content"], env.config
        assert reply["resultCode"] == 0
        found = list(addresses(content))
        assert len(found) == 10 and all(IP in address for address in found)
        assert content["cmd_servers"][0]["port"] == config.cmd_port
        assert content["cmd_servers"][0]["udp_port"] == config.udp_port
        assert content["udp_servers"] == [{"ip": IP, "port": config.udp_port}]
        assert content["stun_servers"] == [{"ip": IP, "port": config.stun_port}]
        assert [s["port"] for s in content["p2p_servers"]] == [config.p2p_port]
        assert content["p2p_encrypt_servers"][0]["port"] == config.p2p_enc_port
        for key in ("oss_setting", "oss_setting_v2"):
            assert content[key]["endpoint"].endswith(".invalid")


@pytest.mark.asyncio
async def test_event_pictures_hand_the_camera_a_working_storage():
    async with Env(uploads=True) as env:
        (reply,) = await env.http(get(f"/device_check/{UID}"))
        content = reply["content"]
        for key in ("oss_setting", "oss_setting_v2"):
            assert content[key]["bucket"] == "britain"
            assert content[key]["endpoint"] == "http://oss-eu-west-1.aliyuncs.com"
        session, *_ = await (await env.cmd()).register()
        assert session["oss_info"] == OSS_INFO


def test_storage_credentials_have_the_shape_of_the_vendor():
    assert re.fullmatch(r"STS\.[A-Za-z0-9]{25}", OSS_INFO["access_key_id"])
    assert re.fullmatch(r"[A-Za-z0-9+/]{44}", OSS_INFO["access_key_secret"])
    assert re.fullmatch(r"CAIS[A-Za-z0-9+/]{608}AA==", OSS_INFO["security_token"])
    assert re.fullmatch(r"[A-Za-z0-9]{16}", OSS_PK)


@pytest.mark.asyncio
async def test_stun_server_stays_silent():
    async with Env() as env:
        await (await env.cmd()).register()
        transport, peer = await env.udp(env.config.stun_port)
        body = json.dumps({"cmd": "login", "udid": UID}).encode()
        transport.sendto(b"\x80\x62\0\0" + bytes(8) + body)
        with pytest.raises(TimeoutError):
            await peer.recv(0.1)


@pytest.mark.asyncio
async def test_http_connection_is_reused_and_other_paths_are_accepted():
    async with Env() as env:
        post = b"POST /x HTTP/1.1\r\nContent-Length: 3\r\n\r\nabc"
        other, posted, config = await env.http(
            get("/device_sdcard_missed_accept/x/1"), post, get(f"/device_check/{UID}")
        )
        assert other == posted == {"resultCode": 0, "msg": "", "content": {}}
        assert "cmd_servers" in config["content"]


@pytest.mark.asyncio
async def test_register_without_newline_gets_session_then_trigger():
    async with Env() as env:
        camera = await env.cmd()
        session, viewer, status = await camera.register()
        assert session["what"] == 131090
        assert (session["ip"], session["pk"]) == (IP, media_key(UID))
        assert env.keys == [media_key(UID).encode()]
        assert [session[k] for k in ("video_port", "audio_port", "speak_port")] == [
            40001,
            40002,
            40003,
        ]
        assert (session["oss_info"], session["oss_pk"]) == (OSS_INFO, OSS_PK)
        assert {d["ip"] for d in session["web_domain"]} == {IP}
        assert viewer == {"peer": UID, "uid": UID, "what": 131093}
        assert status == {"sn": 2, "username": "", "what": 131087}
        (hello,) = env.hellos
        assert (hello.uid, hello.wakeup_type) == (UID, "RING")
        assert (hello.firmware, hello.mac) == ("355", REGISTER["mac"])
        assert (hello.remote_ip, hello.raw) == ("127.0.0.1", REGISTER)


@pytest.mark.asyncio
async def test_session_time_is_utc_plus_8():
    async with Env() as env:
        camera = await env.cmd()
        session, *_ = await camera.register()
    sent = datetime.fromisoformat(session["time"] + "+08:00")
    assert abs((datetime.now(timezone.utc) - sent).total_seconds()) < 60


@pytest.mark.asyncio
async def test_register_split_into_single_bytes():
    async with Env() as env:
        camera = await env.cmd()
        for byte in json.dumps(REGISTER).encode():
            camera.writer.write(bytes([byte]))
            await asyncio.sleep(0)
        assert (await camera.recv())["what"] == 131090


@pytest.mark.asyncio
async def test_merged_telemetry_reaches_on_properties():
    async with Env() as env:
        camera = await env.cmd()
        await camera.register()
        camera.send(
            {"what": 131090, "uid": UID, "err_no": 0, "ret": 0},
            {"uid": UID, "what": 131093, "properties": PROPERTIES, "ret": 0},
            {
                "sn": 2,
                "what": 131087,
                "uid": UID,
                "info": {"battery_level": 611, "username": ["user@example.test"]},
            },
            {
                "what": 131100,
                "uid": UID,
                "content": {"properties": {"sd_size": 7385}, "unread_event": 0},
            },
        )
        assert await camera.recv() == {"err_no": 0, "uid": UID, "what": 131100}
        assert env.properties == [
            (UID, PROPERTIES),
            (UID, {"battery_level": 611}),
            (UID, {"sd_size": 7385}),
        ]


@pytest.mark.asyncio
async def test_status_is_polled_while_connected():
    async with Env(status_interval=0.02) as env:
        camera = await env.cmd()
        await camera.register()
        polls = [await camera.recv() for _ in range(3)]
        assert [(p["what"], p["sn"]) for p in polls] == [
            (131087, 3),
            (131087, 4),
            (131087, 5),
        ]


@pytest.mark.asyncio
async def test_disconnect_is_reported_only_for_registered_cameras():
    async with Env() as env:
        probe = await env.cmd()
        probe.writer.transport.abort()
        camera = await env.cmd()
        await camera.register()
        assert env.gone == []
        camera.writer.close()
        await until(lambda: env.gone)
        assert env.gone == [UID]


@pytest.mark.asyncio
async def test_reconnect_replaces_the_stale_connection():
    async with Env() as env:
        stale, fresh = await env.cmd(), await env.cmd()
        await stale.register()
        await fresh.register()
        assert await asyncio.wait_for(stale.reader.read(), 2) == b""
        assert len(env.hellos) == 2 and env.gone == []
        fresh.writer.close()
        await until(lambda: env.gone)
        assert env.gone == [UID]


@pytest.mark.asyncio
async def test_second_uid_is_ignored():
    async with Env() as env:
        first, second = await env.cmd(), await env.cmd()
        await first.register()
        second.send({**REGISTER, "uid": OTHER_UID})
        assert await asyncio.wait_for(second.reader.read(), 2) == b""
        assert [h.uid for h in env.hellos] == [UID] and env.gone == []


@pytest.mark.asyncio
async def test_unexpected_uid_gets_no_reply_anywhere():
    async with Env(expected_uid=UID) as env:
        stranger = await env.cmd()
        stranger.send({**REGISTER, "uid": OTHER_UID})
        assert await asyncio.wait_for(stranger.reader.read(), 2) == b""
        with pytest.raises(asyncio.IncompleteReadError):
            await env.http(get(f"/device_check/{OTHER_UID}"))
        transport, peer = await env.udp(env.config.udp_port)
        transport.sendto(keepalive(uid=OTHER_UID))
        assert await drain(peer) == []
        assert env.hellos == []
        await (await env.cmd()).register()
        assert len(await env.http(get(f"/device_check/{UID}"))) == 1
        assert [h.uid for h in env.hellos] == [UID]


@pytest.mark.asyncio
async def test_camera_that_may_not_pair_leaves_the_pairing_open():
    async with Env(can_pair=lambda uid: uid != OTHER_UID) as env:
        stranger = await env.cmd()
        stranger.send({**REGISTER, "uid": OTHER_UID})
        assert await asyncio.wait_for(stranger.reader.read(), 2) == b""
        with pytest.raises(asyncio.IncompleteReadError):
            await env.http(get(f"/device_check/{OTHER_UID}"))
        transport, peer = await env.udp(env.config.udp_port)
        transport.sendto(keepalive(uid=OTHER_UID))
        assert await drain(peer) == []
        await (await env.cmd()).register()
        assert [h.uid for h in env.hellos] == [UID]


@pytest.mark.asyncio
async def test_pairing_outlives_a_restart():
    env = Env()
    async with env:
        await (await env.cmd()).register()
    async with env:
        stranger = await env.cmd()
        stranger.send({**REGISTER, "uid": OTHER_UID})
        assert await asyncio.wait_for(stranger.reader.read(), 2) == b""


@pytest.mark.asyncio
async def test_client_that_does_not_read_is_dropped(monkeypatch):
    monkeypatch.setattr(control, "_DRAIN_TIMEOUT", 0.1)
    report = json.dumps({"what": 131100, "pad": "x" * 60}).encode()
    async with Env() as env:
        loop = asyncio.get_running_loop()

        async def flood(sock):
            while True:
                await loop.sock_sendall(sock, report * 40)

        with socket.socket() as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
            sock.setblocking(False)
            await loop.sock_connect(sock, ("127.0.0.1", env.config.cmd_port))
            await loop.sock_sendall(sock, json.dumps(REGISTER).encode())
            flooding = asyncio.create_task(flood(sock))
            async with asyncio.timeout(20):
                while not env.gone:
                    await asyncio.sleep(0.01)
            flooding.cancel()
            await asyncio.gather(flooding, return_exceptions=True)


@pytest.mark.asyncio
async def test_buffered_messages_do_not_hold_the_event_loop():
    turns, seen = 0, []

    async def count_turns():
        nonlocal turns
        while True:
            turns += 1
            await asyncio.sleep(0)

    env = Env(on_properties=lambda uid, values: seen.append(turns))
    reader, writer = asyncio.StreamReader(), Mock(drain=AsyncMock())
    writer.get_extra_info.return_value = ("127.0.0.1", 1)
    message = {"what": 131093, "properties": PROPERTIES}
    reader.feed_data(json.dumps(REGISTER).encode() + json.dumps(message).encode() * 1000)
    reader.feed_eof()
    counting = asyncio.create_task(count_turns())
    await env.server._serve_cmd(reader, writer)
    counting.cancel()
    assert len(seen) == 1000
    assert max(seen.count(turn) for turn in set(seen)) <= 64


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "data", [b"{}" * 2000, b'{"a":"' + b"x" * 20_000], ids=["batch", "message"]
)
async def test_oversized_batch_or_message_drops_the_client(data):
    async with Env() as env:
        camera = await env.cmd()
        await camera.register()
        camera.writer.write(data)
        await until(lambda: env.gone)


@pytest.mark.asyncio
async def test_clients_outside_the_local_network_get_nothing(monkeypatch):
    for module in (clients, control):
        monkeypatch.setattr(module, "is_local_client", lambda host: False)
    async with Env() as env:
        camera = await env.cmd()
        with pytest.raises((AssertionError, ConnectionError)):
            await camera.register()
        with pytest.raises((asyncio.IncompleteReadError, ConnectionError)):
            await env.http(get(f"/device_check/{UID}"))
        transport, peer = await env.udp(env.config.udp_port)
        transport.sendto(keepalive())
        assert await drain(peer) == []
        assert env.hellos == []


@pytest.mark.asyncio
async def test_failing_callback_keeps_the_session():
    def fail(*args):
        raise RuntimeError("boom")

    async with Env(on_hello=fail, on_properties=fail) as env:
        camera = await env.cmd()
        await camera.register()
        camera.send({"what": 131093, "properties": PROPERTIES})
        camera.send({"what": 131100, "content": None})
        assert (await camera.recv())["what"] == 131100


def keepalive(rand=2448, uid=UID):
    return json.dumps({"what": 131088, "uid": uid, "k": "x", "rand": rand}).encode()


def announce():
    return b'{"what":131001,"uid":"%s", "sn":0}' % UID.encode()


async def drain(peer, quiet=0.1):
    """Collect datagrams until none arrives for `quiet` seconds."""
    packets = []
    while True:
        try:
            packets.append(await peer.recv(quiet))
        except TimeoutError:
            return packets


def wakes(packets):
    """Return (rand, counter) of every wake datagram."""
    found = []
    for packet in packets:
        body, _, count = packet.rpartition(b"}")
        message = json.loads(body + b"}")
        if message["what"] == 132000:
            assert message["uid"] == UID
            found.append((message["rand"], int(count)))
    return found


@pytest.fixture
def fast_burst(monkeypatch):
    monkeypatch.setattr(control, "_WAKE_PAUSES", (0.0, 0.0, 0.0, 0.01))


async def asleep(env):
    """Register and disconnect a camera, then return its keepalive socket."""
    camera = await env.cmd()
    await camera.register()
    camera.writer.close()
    await until(lambda: env.gone)
    return await env.udp(env.config.udp_port)


@pytest.mark.asyncio
async def test_ordinary_keepalives_are_only_echoed():
    async with Env() as env:
        transport, peer = await asleep(env)
        for junk in (b"", b"\xff", b"[]", b"{", announce()):
            transport.sendto(junk)
        sent = [keepalive(rand) for rand in (1, 1, 2)]
        for data in sent:
            transport.sendto(data)
        assert await drain(peer) == sent


@pytest.mark.asyncio
async def test_first_keepalive_of_an_unregistered_camera_wakes_it_once(fast_burst):
    async with Env(wake_timeout=0.2) as env:
        transport, peer = await env.udp(env.config.udp_port)
        transport.sendto(keepalive(7))
        packets = await drain(peer)
        assert packets[0] == keepalive(7)
        assert wakes(packets) == [(7, 1), (7, 2), (7, 3), (7, 4)]
        await asyncio.sleep(0.2)
        transport.sendto(keepalive(7))
        assert await drain(peer) == [keepalive(7)]


@pytest.mark.asyncio
async def test_known_camera_is_left_asleep_after_a_start(fast_burst, monkeypatch):
    async with Env(expected_uid=UID) as env:
        transport, peer = await env.udp(env.config.udp_port)
        transport.sendto(keepalive(7))
        assert await drain(peer) == [keepalive(7)]
        assert env.server.is_camera_heard
        monkeypatch.setattr(control, "_CAMERA_SILENCE", 0.0)
        assert not env.server.is_camera_heard
        env.server.request_wake()
        assert wakes(await drain(peer)) == [(7, 1), (7, 2), (7, 3), (7, 4)]


@pytest.mark.asyncio
@pytest.mark.parametrize("uid", ["", "short", "../../../etc/passwd", "a" * 65, "<b>camera</b>"])
async def test_malformed_uid_is_refused(uid, caplog):
    async with Env() as env:
        camera = await env.cmd()
        camera.send({**REGISTER, "uid": uid})
        assert await asyncio.wait_for(camera.reader.read(), 2) == b""
        assert env.hellos == []
    assert len(uid) < 9 or uid not in caplog.text


@pytest.mark.asyncio
async def test_connections_of_one_host_are_limited():
    async with Env() as env:
        cameras = [await env.cmd() for _ in range(9)]
        assert await asyncio.wait_for(cameras[-1].reader.read(), 2) == b""
        assert len(await cameras[0].register()) == 3


@pytest.mark.asyncio
async def test_restart_allows_another_bootstrap(fast_burst):
    env = Env(wake_timeout=0.05)
    for _ in range(2):
        async with env:
            transport, peer = await env.udp(env.config.udp_port)
            transport.sendto(keepalive())
            assert wakes(await drain(peer))


@pytest.mark.asyncio
@pytest.mark.parametrize("woke", [True, False])
async def test_failed_bootstrap_warns_once(fast_burst, caplog, woke):
    async with Env(wake_timeout=0.1) as env:
        transport, _ = await env.udp(env.config.udp_port)
        transport.sendto(keepalive())
        if woke:
            transport.sendto(announce())
        await asyncio.sleep(0.2)
        env.server.request_wake()
        await asyncio.sleep(0.2)
        (record,) = [r for r in caplog.records if r.levelname == "WARNING"]
        text = record.getMessage()
        assert f"UDP port {env.config.udp_port}" in text
        assert f"command port {env.config.cmd_port}" in text
        assert ("woke up" in text) is woke


@pytest.mark.asyncio
async def test_successful_bootstrap_does_not_warn(fast_burst, caplog):
    async with Env(wake_timeout=0.1) as env:
        transport, _ = await env.udp(env.config.udp_port)
        transport.sendto(keepalive())
        camera = await env.cmd()
        await camera.register()
        await asyncio.sleep(0.2)
        assert not [r for r in caplog.records if r.levelname == "WARNING"]


@pytest.mark.asyncio
async def test_requested_wake_uses_the_latest_keepalive_at_once(fast_burst):
    async with Env() as env:
        transport, old = await asleep(env)
        transport.sendto(keepalive(1))
        await drain(old)
        transport, peer = await env.udp(env.config.udp_port)
        transport.sendto(keepalive(2))
        await drain(peer)
        env.server.request_wake()
        assert wakes(await drain(peer)) == [(2, 1), (2, 2), (2, 3), (2, 4)]
        assert await drain(old, 0.02) == []


@pytest.mark.asyncio
async def test_wake_requested_before_any_keepalive_waits_for_one(fast_burst):
    async with Env() as env:
        transport, peer = await asleep(env)
        env.server.request_wake()
        transport.sendto(keepalive())
        assert len(wakes(await drain(peer))) == 4


@pytest.mark.asyncio
async def test_armed_wake_repeats_on_keepalives_until_registration(fast_burst):
    async with Env() as env:
        transport, peer = await asleep(env)
        env.server.request_wake()
        for rand in (1, 2):
            transport.sendto(keepalive(rand))
            assert {r for r, _ in wakes(await drain(peer))} == {rand}
        camera = await env.cmd()
        await camera.register()
        transport.sendto(keepalive(3))
        assert await drain(peer) == [keepalive(3)]


@pytest.mark.asyncio
async def test_registration_cuts_the_burst(monkeypatch):
    monkeypatch.setattr(control, "_WAKE_PAUSES", (0.0, 0.3))
    async with Env() as env:
        transport, peer = await env.udp(env.config.udp_port)
        transport.sendto(keepalive())
        assert len(wakes(await drain(peer))) == 1
        await (await env.cmd()).register()
        assert await drain(peer, 0.4) == []


@pytest.mark.asyncio
async def test_armed_wake_expires(fast_burst):
    async with Env(wake_timeout=0.1) as env:
        transport, peer = await asleep(env)
        env.server.request_wake()
        await asyncio.sleep(0.15)
        transport.sendto(keepalive())
        assert await drain(peer) == [keepalive()]


@pytest.mark.asyncio
async def test_message_of_an_awake_camera_fulfils_the_wake_request(fast_burst):
    async with Env() as env:
        camera = await env.cmd()
        await camera.register()
        env.server.request_wake()
        camera.send({"what": 131093, "properties": PROPERTIES})
        await until(lambda: env.properties)
        camera.writer.close()
        await until(lambda: env.gone)
        transport, peer = await env.udp(env.config.udp_port)
        transport.sendto(keepalive())
        assert await drain(peer) == [keepalive()]


@pytest.mark.asyncio
async def test_end_session_exchange():
    async with Env(status_interval=0.05) as env:
        assert env.server.connected is False
        env.server.end_session()
        camera = await env.cmd()
        await camera.register()
        assert env.server.connected is True
        env.server.end_session()
        assert await asyncio.wait_for(camera.reader.readline(), 2) == (
            b'{"what":131081}\n'
        )
        await asyncio.sleep(0.1)
        camera.send({"what": 131100, "uid": UID, "content": {"properties": {"a": 1}}})
        assert await camera.recv() == {"err_no": 0, "uid": UID, "what": 131100}
        assert env.server.connected is True
        camera.writer.write_eof()
        assert await asyncio.wait_for(camera.reader.read(), 2) == b""
        await until(lambda: env.gone)
        assert env.server.connected is False
        assert env.properties == [(UID, {"a": 1})]


@pytest.mark.asyncio
async def test_wake_requested_while_falling_asleep_is_kept(fast_burst):
    async with Env() as env:
        camera = await env.cmd()
        await camera.register()
        env.server.end_session()
        env.server.request_wake()
        camera.writer.close()
        await until(lambda: env.gone)
        transport, peer = await env.udp(env.config.udp_port)
        transport.sendto(keepalive())
        assert len(wakes(await drain(peer))) == 4


@pytest.mark.asyncio
async def test_wake_is_delivered_to_a_camera_that_left_its_connection_open(fast_burst):
    async with Env() as env:
        await (await env.cmd()).register()
        transport, peer = await env.udp(env.config.udp_port)
        env.server.request_wake()
        assert await drain(peer) == []
        transport.sendto(keepalive())
        assert len(wakes(await drain(peer))) == 4
        assert env.server.connected


@pytest.mark.asyncio
async def test_sleep_report_does_not_fulfil_the_wake_request(fast_burst):
    async with Env() as env:
        camera = await env.cmd()
        await camera.register()
        env.server.request_wake()
        camera.send({"what": 131100, "content": None})
        await camera.recv()
        transport, peer = await env.udp(env.config.udp_port)
        transport.sendto(keepalive())
        assert len(wakes(await drain(peer))) == 4


@pytest.mark.asyncio
@pytest.mark.parametrize("ip", ["127.0.0.1", "127.0.0.2"])
async def test_keepalive_during_a_session_does_not_end_it(ip):
    async with Env(status_interval=0.05) as env:
        camera = await env.cmd()
        await camera.register()
        transport, peer = await env.udp(env.config.udp_port, ip)
        transport.sendto(keepalive())
        assert len(await drain(peer, 0.02)) == (ip == "127.0.0.1")
        assert (await camera.recv())["what"] == 131087
        assert (await camera.recv())["what"] == 131087
        env.server.end_session()
        while (message := await camera.recv())["what"] == 131087:
            pass
        assert message == {"what": 131081}


@pytest.mark.asyncio
async def test_foreign_keepalive_does_not_replace_the_wake_address(fast_burst):
    async with Env() as env:
        transport, peer = await asleep(env)
        transport.sendto(keepalive(1))
        await drain(peer)
        foreign, stranger = await env.udp(env.config.udp_port, "127.0.0.2")
        foreign.sendto(keepalive(2))
        env.server.request_wake()
        assert {rand for rand, _ in wakes(await drain(peer))} == {1}
        assert await drain(stranger) == []


@pytest.mark.asyncio
async def test_new_address_is_accepted_once_the_known_one_is_silent(
    fast_burst, monkeypatch
):
    monkeypatch.setattr(control, "_PEER_SILENCE", 0.3)
    async with Env() as env:
        transport, peer = await asleep(env)
        moved, moved_peer = await env.udp(env.config.udp_port, "127.0.0.2")
        for _ in range(4):
            await asyncio.sleep(0.1)
            transport.sendto(keepalive(1))
            await peer.recv()
            moved.sendto(keepalive(2))
        assert await drain(moved_peer, 0.05) == []
        await asyncio.sleep(0.3)
        moved.sendto(keepalive(2))
        assert await drain(moved_peer) == [keepalive(2)]
        env.server.request_wake()
        assert len(wakes(await drain(moved_peer))) == 4


@pytest.mark.asyncio
async def test_registration_from_a_new_address_moves_the_camera():
    async with Env() as env:
        old, old_peer = await asleep(env)
        await (await env.cmd("127.0.0.2")).register()
        assert env.hellos[-1].remote_ip == "127.0.0.2"
        new, new_peer = await env.udp(env.config.udp_port, "127.0.0.2")
        old.sendto(keepalive())
        new.sendto(keepalive())
        assert await drain(new_peer) == [keepalive()]
        assert await drain(old_peer) == []


def stun(message):
    body = json.dumps(message).encode()
    return b"\x80\x62\0\0" + struct.pack("<2I", 5, 12 + len(body)) + body


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["p2p_port", "p2p_enc_port"])
async def test_stun_login_handshake_and_heartbeat(name):
    async with Env() as env:
        port = getattr(env.config, name)
        await (await env.cmd()).register()
        transport, peer = await env.udp(port)
        transport.sendto(b"\x80\x62")
        transport.sendto(stun({"cmd": "login", "udid": UID, "k": "", "rflag": 0}))
        packets = [await peer.recv() for _ in range(7)]
        for seq, packet in enumerate(packets):
            assert packet[:4] == b"\x80\x62\0\0"
            assert struct.unpack_from("<2I", packet, 4) == (seq, len(packet))
        messages = [json.loads(packet[12:]) for packet in packets]
        assert [m["cmd"] for m in messages] == [
            "login",
            "trash",
            "state",
            "state",
            "ack",
            "can-send",
            "can-schedule",
        ]
        assert (messages[0]["ip"], messages[0]["port"]) == (IP, port)
        assert messages[0]["uuid"] == messages[4]["peer"] == UID
        assert messages[1]["encryptEnable"] == 0
        assert messages[1]["externalPort"] == 40001
        transport.sendto(stun({"cmd": "heartbeat", "udid": UID, "rflag": 0}))
        assert json.loads((await peer.recv())[12:]) == {
            "cmd": "heartbeat",
            "err_no": 0,
            "rflag": 1,
        }


@pytest.mark.asyncio
async def test_stun_answers_only_the_registered_camera():
    login = stun({"cmd": "login", "udid": UID})
    async with Env() as env:
        transport, peer = await env.udp(env.config.p2p_port)
        foreign, stranger = await env.udp(env.config.p2p_port, "127.0.0.2")
        transport.sendto(login)
        assert await drain(peer) == []
        await (await env.cmd()).register()
        foreign.sendto(login)
        transport.sendto(login)
        assert len(await drain(peer)) == 7
        assert await drain(stranger) == []


@pytest.mark.asyncio
async def test_start_failure_releases_every_port():
    env = Env()
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as taken:
        taken.bind(("127.0.0.1", env.config.p2p_enc_port))
        with pytest.raises(OSError):
            await env.server.start()
    async with env:
        assert len(await env.http(get(f"/device_check/{UID}"))) == 1


@pytest.mark.asyncio
async def test_stop_closes_live_connections():
    async with Env() as env:
        camera = await env.cmd()
        await camera.register()
        await asyncio.wait_for(env.server.stop(), 2)
        assert json.loads(await asyncio.wait_for(camera.reader.read(), 2)) == {
            "what": 131081
        }
        assert env.gone == [UID]


def test_media_key_is_fixed_for_a_camera():
    key = media_key(UID)
    assert re.fullmatch(r"[A-Za-z0-9]{16}", key)
    assert media_key(UID) == key != media_key(OTHER_UID)


def test_splitter_handles_braces_in_strings_and_recovers_from_broken_lines():
    splitter = JsonSplitter()
    assert splitter.feed(b'\0noise{"a":"}{\\"","b":{"c":1}}{"d":2}\n{"e":') == [
        {"a": '}{"', "b": {"c": 1}},
        {"d": 2},
    ]
    assert splitter.feed(b'3}{"broken":[\n{bad}{"f":4}') == [{"e": 3}, {"f": 4}]


@pytest.mark.asyncio
async def test_ring_volume_is_sent_and_its_echo_reported():
    results = []
    async with Env(on_property_set=lambda *args: results.append(args)) as env:
        with pytest.raises(ConnectionError):
            env.server.set_property("ring_volume", 40)
        camera = await env.cmd()
        session, *_ = await camera.register()
        assert {"category": "ring_volume", "value": 55} in session["properties"]
        assert {"category": "PIR", "value": 256} in session["properties"]

        env.server.set_property("ring_volume", 40)
        request = await camera.recv()
        assert request == {
            "properties": [{"category": "ring_volume", "value": 40}],
            "uid": UID,
            "what": 131092,
        }
        camera.send({**request, "ret": 0}, {**request, "ret": -1})
        await until(lambda: len(results) == 2)
        assert results == [
            (UID, {"ring_volume": 40}, True),
            (UID, {"ring_volume": 40}, False),
        ]

        env.server.ring_volume = 40
        env.server.motion_level = 0
        session, *_ = await (await env.cmd()).register()
        assert {"category": "ring_volume", "value": 40} in session["properties"]
        assert {"category": "PIR", "value": 0} in session["properties"]


@pytest.mark.asyncio
async def test_card_is_formatted_only_by_an_awake_camera():
    answers = []
    async with Env(on_card_formatted=lambda *args: answers.append(args)) as env:
        with pytest.raises(ConnectionError):
            env.server.format_card()
        camera = await env.cmd()
        await camera.register()
        env.server.format_card()
        assert await camera.recv() == {"uid": "hasslocal", "what": 131097}
        answer = {
            "what": 131097,
            "info": {"tf_volume": 7385, "tf_free_space": 7385},
            "uid": UID,
            "err_no": 0,
            "ret": 0,
        }
        camera.send(answer)
        await until(lambda: answers)
        assert answers == [(UID, answer)]
        env.server.end_session()
        with pytest.raises(ConnectionError):
            env.server.format_card()


@pytest.mark.asyncio
async def test_session_without_video_has_no_ports_and_no_key():
    async with Env() as env:
        env.server.streams = False
        session, *_ = await (await env.cmd()).register(wakeup_type="WIFI")
        ports = [session[key] for key in ("video_port", "audio_port", "speak_port")]
        assert (ports, session["pk"]) == ([0, 0, 0], "")


@pytest.mark.asyncio
@pytest.mark.parametrize("wakeup_type", ["RING", "PIR"])
async def test_visit_gets_ports_while_a_wake_without_video_is_pending(wakeup_type):
    async with Env() as env:
        env.server.streams = False
        session, *_ = await (await env.cmd()).register(wakeup_type=wakeup_type)
        assert (session["video_port"], len(session["pk"])) == (40001, 16)
