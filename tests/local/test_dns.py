import asyncio
import socket
import struct

import pytest
from local import dns
from local.dns import DnsServer, is_local_client

HOST = "api.example.test"
STORAGE = "bucket.storage.test"
ANSWER = "192.168.7.7"
A, AAAA, HTTPS, TXT, ANY = 1, 28, 65, 16, 255


def free_port():
    while True:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
            udp.bind(("127.0.0.1", 0))
            port = udp.getsockname()[1]
            with socket.socket() as tcp:
                try:
                    tcp.bind(("127.0.0.1", port))
                except OSError:
                    continue
                return port


def query(name, qtype=A, qid=0x1234, qclass=1):
    labels = b"".join(bytes([len(p)]) + p.encode() for p in name.split("."))
    return (
        struct.pack("!6H", qid, 0x0100, 1, 0, 0, 0)
        + labels
        + b"\0"
        + struct.pack("!2H", qtype, qclass)
    )


def upstream_reply(data):
    return data[:2] + b"\x81\x80" + data[4:] + b"UPSTREAM"


def rcode(reply):
    return reply[3] & 0x0F


def ancount(reply):
    return struct.unpack_from("!H", reply, 6)[0]


class Upstream(asyncio.DatagramProtocol):
    """Resolver double; `delay` maps a query to seconds, or None for silence."""

    def __init__(self, delay):
        self.delay, self.seen = delay, []

    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data, addr):
        self.seen.append(data)
        delay = self.delay(data)
        if delay is not None:
            asyncio.get_running_loop().call_later(
                delay, self.transport.sendto, upstream_reply(data), addr
            )


class Client(asyncio.DatagramProtocol):
    def __init__(self):
        self.received = asyncio.Queue()

    def datagram_received(self, data, addr):
        self.received.put_nowait(data)


class Env:
    def __init__(self, delay=lambda data: 0, timeout=2.0):
        self.port, self.upstream_port = free_port(), free_port()
        self.upstream = Upstream(delay)
        self.server = DnsServer(
            hosts=(HOST, STORAGE),
            answer_ip=ANSWER,
            upstream="127.0.0.1",
            host="127.0.0.1",
            port=self.port,
            upstream_port=self.upstream_port,
            timeout=timeout,
        )

    async def _upstream_tcp(self, reader, writer):
        (size,) = struct.unpack("!H", await reader.readexactly(2))
        data = await reader.readexactly(size)
        self.upstream.seen.append(data)
        reply = upstream_reply(data)
        writer.write(struct.pack("!H", len(reply)) + reply)
        await writer.drain()
        writer.close()

    async def __aenter__(self):
        loop = asyncio.get_running_loop()
        self.up_udp, _ = await loop.create_datagram_endpoint(
            lambda: self.upstream, local_addr=("127.0.0.1", self.upstream_port)
        )
        self.up_tcp = await asyncio.start_server(
            self._upstream_tcp, "127.0.0.1", self.upstream_port
        )
        await self.server.start()
        self.transport, self.client = await loop.create_datagram_endpoint(
            Client, remote_addr=("127.0.0.1", self.port)
        )
        return self

    async def __aexit__(self, *exc):
        self.transport.close()
        await self.server.stop()
        self.up_udp.close()
        self.up_tcp.close()

    async def recv(self, timeout=2):
        return await asyncio.wait_for(self.client.received.get(), timeout)

    async def ask(self, data):
        self.transport.sendto(data)
        return await self.recv()

    async def ask_tcp(self, *queries):
        reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
        replies = []
        for data in queries:
            writer.write(struct.pack("!H", len(data)) + data)
            (size,) = struct.unpack("!H", await reader.readexactly(2))
            replies.append(await reader.readexactly(size))
        writer.close()
        return replies


@pytest.mark.asyncio
@pytest.mark.parametrize("name", [HOST, HOST.upper(), "aPi.ExAmple.tEst", STORAGE])
async def test_spoofed_host_resolves_locally(name):
    async with Env() as env:
        asked = query(name)
        reply = await env.ask(asked)
        assert reply[:2] == asked[:2]
        assert rcode(reply) == 0 and ancount(reply) == 1
        assert asked[12:] in reply
        ttl, size = struct.unpack("!IH", reply[-10:-4])
        assert 0 < ttl <= 60 and size == 4
        assert socket.inet_ntoa(reply[-4:]) == ANSWER
        assert env.upstream.seen == []


@pytest.mark.asyncio
@pytest.mark.parametrize("qtype", [AAAA, HTTPS, TXT, ANY])
async def test_other_types_of_spoofed_host_are_empty(qtype):
    async with Env() as env:
        reply = await env.ask(query(HOST, qtype))
        assert rcode(reply) == 0 and ancount(reply) == 0
        assert env.upstream.seen == []


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["other.test", f"sub.{HOST}", "example.test"])
async def test_other_names_are_forwarded_unmodified(name):
    async with Env() as env:
        asked = query(name, AAAA) + b"trailing bytes"
        assert await env.ask(asked) == upstream_reply(asked)
        assert env.upstream.seen == [asked]


@pytest.mark.asyncio
async def test_concurrent_queries_with_equal_ids_get_their_own_replies():
    slow, fast = query("slow.test", qid=7), query("fast.test", qid=7)
    async with Env(delay=lambda d: 0.2 if b"slow" in d else 0) as env:
        env.transport.sendto(slow)
        env.transport.sendto(fast)
        assert await env.recv() == upstream_reply(fast)
        assert await env.recv() == upstream_reply(slow)


@pytest.mark.asyncio
async def test_silent_upstream_gives_servfail_without_blocking_others():
    async with Env(delay=lambda d: None, timeout=0.2) as env:
        asked = query("dead.test", qid=99)
        env.transport.sendto(asked)
        assert ancount(await env.ask(query(HOST))) == 1
        reply = await env.recv()
        assert reply[:2] == asked[:2] and rcode(reply) == 2
        assert reply[12:] == asked[12:]


@pytest.mark.asyncio
async def test_tcp_spoofs_and_forwards_on_one_connection():
    async with Env() as env:
        other = query("other.test")
        spoofed, empty, forwarded = await env.ask_tcp(
            query(HOST), query(HOST, AAAA), other
        )
        assert socket.inet_ntoa(spoofed[-4:]) == ANSWER
        assert ancount(empty) == 0
        assert forwarded == upstream_reply(other)


@pytest.mark.asyncio
async def test_garbage_does_not_kill_the_listener():
    async with Env(delay=lambda d: None, timeout=0.1) as env:
        for junk in (b"", b"x", b"\0" * 12, query(HOST)[:20], b"\xff" * 40):
            env.transport.sendto(junk)
        env.transport.sendto(query(HOST, qid=0x4242))
        while (reply := await env.recv())[:2] != b"\x42\x42":
            pass
        assert ancount(reply) == 1


@pytest.mark.parametrize(
    ("address", "allowed"),
    [
        ("10.1.2.3", True),
        ("172.31.0.1", True),
        ("192.168.0.1", True),
        ("127.0.0.1", True),
        ("169.254.1.1", True),
        ("::1", True),
        ("fe80::1", True),
        ("::ffff:192.168.0.1", True),
        ("172.32.0.1", False),
        ("203.0.113.1", False),
        ("2001:db8::1", False),
        ("::ffff:203.0.113.1", False),
        ("nonsense", False),
    ],
)
def test_client_filter(address, allowed):
    assert is_local_client(address) is allowed


@pytest.mark.asyncio
async def test_refused_client_gets_nothing(monkeypatch):
    async with Env() as env:
        monkeypatch.setattr(dns, "is_local_client", lambda host: False)
        env.transport.sendto(query(HOST))
        with pytest.raises(asyncio.TimeoutError):
            await env.recv(0.2)
        with pytest.raises((asyncio.IncompleteReadError, ConnectionError)):
            await env.ask_tcp(query(HOST))


async def connect_tcp(env, count, ip="127.0.0.1"):
    return [
        await asyncio.open_connection("127.0.0.1", env.port, local_addr=(ip, 0))
        for _ in range(count)
    ]


async def ask_on(connection, data):
    reader, writer = connection
    writer.write(struct.pack("!H", len(data)) + data)
    (size,) = struct.unpack("!H", await reader.readexactly(2))
    return await reader.readexactly(size)


@pytest.mark.asyncio
async def test_idle_tcp_connections_do_not_starve_udp(monkeypatch):
    monkeypatch.setattr(dns, "_MAX_PENDING", 4)
    async with Env() as env:
        idle = await connect_tcp(env, 6)
        for connection in idle:
            assert ancount(await ask_on(connection, query(HOST))) == 1
        asked = query("other.test")
        assert await env.ask(asked) == upstream_reply(asked)
        for _, writer in idle:
            writer.close()


@pytest.mark.asyncio
async def test_tcp_connections_are_limited_per_host_and_in_total(monkeypatch):
    monkeypatch.setattr(dns, "_MAX_TCP_PER_HOST", 2)
    monkeypatch.setattr(dns, "_MAX_TCP_CLIENTS", 3)
    async with Env() as env:
        first = await connect_tcp(env, 3)
        for connection in first[:2]:
            await ask_on(connection, query(HOST))
        with pytest.raises((asyncio.IncompleteReadError, ConnectionError)):
            await ask_on(first[2], query(HOST))
        (second,) = await connect_tcp(env, 1, "127.0.0.2")
        await ask_on(second, query(HOST))
        (third,) = await connect_tcp(env, 1, "127.0.0.3")
        with pytest.raises((asyncio.IncompleteReadError, ConnectionError)):
            await ask_on(third, query(HOST))
        first[0][1].close()
        await asyncio.sleep(0.05)
        (third,) = await connect_tcp(env, 1, "127.0.0.3")
        await ask_on(third, query(HOST))
        for _, writer in (first[1], second, third):
            writer.close()


@pytest.mark.asyncio
async def test_idle_tcp_connection_is_closed(monkeypatch):
    monkeypatch.setattr(dns, "_TCP_IDLE_TIMEOUT", 0.1)
    async with Env() as env:
        ((reader, writer),) = await connect_tcp(env, 1)
        assert await asyncio.wait_for(reader.read(), 2) == b""
        writer.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", [socket.SOCK_DGRAM, socket.SOCK_STREAM])
async def test_start_raises_when_port_is_taken(kind):
    port = free_port()
    server = DnsServer(
        hosts=(HOST, STORAGE), answer_ip=ANSWER, upstream="127.0.0.1",
        host="127.0.0.1", port=port,
    )
    with socket.socket(socket.AF_INET, kind) as taken:
        taken.bind(("127.0.0.1", port))
        if kind == socket.SOCK_STREAM:
            taken.listen()
        with pytest.raises(OSError):
            await server.start()
    await server.start()
    await server.stop()


@pytest.mark.asyncio
async def test_stop_with_query_in_flight_frees_the_port():
    async with Env(delay=lambda d: None, timeout=30) as env:
        env.transport.sendto(query("slow.test"))
        await asyncio.sleep(0.05)
        await asyncio.wait_for(env.server.stop(), 2)
        await env.server.start()
        assert ancount(await env.ask(query(HOST))) == 1
