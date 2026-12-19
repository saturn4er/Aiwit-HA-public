"""DNS server that resolves a few host names to a local address and forwards the rest."""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import logging
import struct
from collections.abc import Iterable
from dataclasses import dataclass

_LOGGER = logging.getLogger(__name__)

_HEADER = struct.Struct("!6H")
_TYPE_A = 1
_CLASS_IN = 1
_CLASS_ANY = 255
_FLAG_QR = 0x8000
_FLAG_RA = 0x0080
_MASK_OPCODE = 0x7800
_MASK_OPCODE_RD = 0x7900
_RCODE_NOERROR = 0
_RCODE_SERVFAIL = 2

_ANSWER_TTL = 60
_MAX_PENDING = 256
_MAX_PENDING_PER_HOST = 64
_MAX_TCP_CLIENTS = 64
_MAX_TCP_PER_HOST = 8
_TCP_IDLE_TIMEOUT = 10.0

_LOCAL_NETWORKS = tuple(
    ipaddress.ip_network(net)
    for net in (
        "10.0.0.0/8",
        "172.16.0.0/12",
        "192.168.0.0/16",
        "127.0.0.0/8",
        "169.254.0.0/16",
        "::1/128",
        "fc00::/7",
        "fe80::/10",
    )
)


@dataclass(frozen=True)
class _Question:
    name: str
    qtype: int
    qclass: int
    wire: bytes


def is_local_client(host: str) -> bool:
    """Tell whether an address is private, loopback or link-local."""
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    if address.version == 6 and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    return any(address in net for net in _LOCAL_NETWORKS)


def _parse_question(message: bytes) -> _Question | None:
    """Return the question of a message that carries exactly one, else None."""
    if len(message) < _HEADER.size or _HEADER.unpack_from(message)[2] != 1:
        return None
    labels = []
    pos = _HEADER.size
    while True:
        if pos >= len(message):
            return None
        length = message[pos]
        pos += 1
        if length == 0:
            break
        if length > 63 or pos + length > len(message):
            return None
        labels.append(message[pos : pos + length])
        pos += length
    if pos + 4 > len(message):
        return None
    qtype, qclass = struct.unpack_from("!2H", message, pos)
    return _Question(
        name=b".".join(labels).decode("latin-1").lower(),
        qtype=qtype,
        qclass=qclass,
        wire=message[_HEADER.size : pos + 4],
    )


def _reply(
    query: bytes, question: _Question | None, rcode: int, answer: bytes = b""
) -> bytes:
    query_id, flags = struct.unpack_from("!2H", query)
    header = _HEADER.pack(
        query_id,
        _FLAG_QR | (flags & _MASK_OPCODE_RD) | _FLAG_RA | rcode,
        1 if question else 0,
        1 if answer else 0,
        0,
        0,
    )
    return header + (question.wire if question else b"") + answer


def _is_reply_to(query: bytes, reply: bytes) -> bool:
    if len(reply) < _HEADER.size or reply[:2] != query[:2] or not reply[2] & 0x80:
        return False
    asked, answered = _parse_question(query), _parse_question(reply)
    if asked is None or answered is None:
        return True
    return (asked.name, asked.qtype, asked.qclass) == (
        answered.name,
        answered.qtype,
        answered.qclass,
    )


class _ListenProtocol(asyncio.DatagramProtocol):
    def __init__(self, server: DnsServer) -> None:
        self._server = server
        self._transport: asyncio.DatagramTransport | None = None
        self._closed = asyncio.Event()

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self._transport = transport  # type: ignore[assignment]

    def connection_lost(self, exc: Exception | None) -> None:
        self._closed.set()

    async def close(self) -> None:
        """Close the socket and wait until its port is free."""
        self._transport.close()
        await self._closed.wait()

    def datagram_received(self, data: bytes, addr: tuple) -> None:
        self._server._on_datagram(self._transport, data, addr)


class _UpstreamProtocol(asyncio.DatagramProtocol):
    """Waits on its own socket for the reply to a single query."""

    def __init__(self, query: bytes) -> None:
        self._query = query
        self.reply: asyncio.Future[bytes] = asyncio.get_running_loop().create_future()

    def datagram_received(self, data: bytes, addr: tuple) -> None:
        if not self.reply.done() and _is_reply_to(self._query, data):
            self.reply.set_result(data)

    def error_received(self, exc: Exception) -> None:
        if not self.reply.done():
            self.reply.set_exception(exc)


class DnsServer:
    """Answers `hosts` with `answer_ip` over UDP and TCP, forwards everything else.

    Only private, loopback and link-local clients are served.
    """

    def __init__(
        self,
        *,
        hosts: Iterable[str],
        answer_ip: str,
        upstream: str,
        host: str = "0.0.0.0",
        port: int = 53,
        upstream_port: int = 53,
        timeout: float = 5.0,
    ) -> None:
        self._hosts = frozenset(host.rstrip(".").lower() for host in hosts)
        self._answer = struct.pack(
            "!3HIH", 0xC00C, _TYPE_A, _CLASS_IN, _ANSWER_TTL, 4
        ) + ipaddress.IPv4Address(answer_ip).packed
        self._upstream = (upstream, upstream_port)
        self._host = host
        self._port = port
        self._timeout = timeout
        self._udp: _ListenProtocol | None = None
        self._tcp: asyncio.Server | None = None
        self._tasks: dict[asyncio.Task, str] = {}
        self._tcp_clients: dict[asyncio.Task, str] = {}

    async def start(self) -> None:
        """Bind both sockets. Raises OSError when the port is taken."""
        loop = asyncio.get_running_loop()
        _, self._udp = await loop.create_datagram_endpoint(
            lambda: _ListenProtocol(self), local_addr=(self._host, self._port)
        )
        try:
            self._tcp = await asyncio.start_server(
                self._serve_tcp, self._host, self._port
            )
        except BaseException:
            await self.stop()
            raise

    async def stop(self) -> None:
        """Close the sockets and drop the queries in flight."""
        if self._udp is not None:
            await self._udp.close()
            self._udp = None
        if self._tcp is not None:
            self._tcp.close()
            self._tcp = None
        tasks = [*self._tasks, *self._tcp_clients]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def _on_datagram(
        self, transport: asyncio.DatagramTransport, data: bytes, addr: tuple
    ) -> None:
        if not is_local_client(addr[0]):
            _LOGGER.debug("Refusing DNS query from non-local client %s", addr[0])
            return
        if len(data) < _HEADER.size or data[2] & 0x80:
            return
        local = self._answer_locally(data)
        if local is not None:
            transport.sendto(local, addr)
            return
        hosts = list(self._tasks.values())
        if len(hosts) >= _MAX_PENDING or hosts.count(addr[0]) >= _MAX_PENDING_PER_HOST:
            transport.sendto(
                _reply(data, _parse_question(data), _RCODE_SERVFAIL), addr
            )
            return
        task = asyncio.get_running_loop().create_task(
            self._relay_datagram(transport, data, addr)
        )
        self._tasks[task] = addr[0]
        task.add_done_callback(self._tasks.pop)

    async def _relay_datagram(
        self, transport: asyncio.DatagramTransport, query: bytes, addr: tuple
    ) -> None:
        reply = await self._resolve(query, self._ask_upstream_udp)
        if not transport.is_closing():
            transport.sendto(reply, addr)

    async def _serve_tcp(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        peer = writer.get_extra_info("peername")
        hosts = list(self._tcp_clients.values())
        if (
            not peer
            or not is_local_client(peer[0])
            or len(hosts) >= _MAX_TCP_CLIENTS
            or hosts.count(peer[0]) >= _MAX_TCP_PER_HOST
        ):
            writer.close()
            return
        task = asyncio.current_task()
        self._tcp_clients[task] = peer[0]
        try:
            while True:
                async with asyncio.timeout(_TCP_IDLE_TIMEOUT):
                    query = await _read_frame(reader)
                if len(query) < _HEADER.size or query[2] & 0x80:
                    return
                reply = self._answer_locally(query)
                if reply is None:
                    reply = await self._resolve(query, self._ask_upstream_tcp)
                writer.write(struct.pack("!H", len(reply)) + reply)
                async with asyncio.timeout(_TCP_IDLE_TIMEOUT):
                    await writer.drain()
        except TimeoutError:
            writer.transport.abort()
        except (OSError, EOFError):
            pass
        finally:
            del self._tcp_clients[task]
            writer.close()

    def _answer_locally(self, query: bytes) -> bytes | None:
        """Build the reply for a name of `hosts`, or None for any other query."""
        if struct.unpack_from("!H", query, 2)[0] & _MASK_OPCODE:
            return None
        question = _parse_question(query)
        if question is None or question.name not in self._hosts:
            return None
        is_address = question.qtype == _TYPE_A and question.qclass in (
            _CLASS_IN,
            _CLASS_ANY,
        )
        return _reply(
            query, question, _RCODE_NOERROR, self._answer if is_address else b""
        )

    async def _resolve(self, query: bytes, ask) -> bytes:
        try:
            async with asyncio.timeout(self._timeout):
                return await ask(query)
        except (OSError, EOFError, TimeoutError) as err:
            _LOGGER.debug("Upstream DNS query failed: %r", err)
            return _reply(query, _parse_question(query), _RCODE_SERVFAIL)

    async def _ask_upstream_udp(self, query: bytes) -> bytes:
        transport, protocol = await asyncio.get_running_loop().create_datagram_endpoint(
            lambda: _UpstreamProtocol(query), remote_addr=self._upstream
        )
        try:
            transport.sendto(query)
            return await protocol.reply
        finally:
            transport.close()

    async def _ask_upstream_tcp(self, query: bytes) -> bytes:
        reader, writer = await asyncio.open_connection(*self._upstream)
        try:
            writer.write(struct.pack("!H", len(query)) + query)
            while True:
                reply = await _read_frame(reader)
                if _is_reply_to(query, reply):
                    return reply
        finally:
            writer.close()
            with contextlib.suppress(OSError):
                await writer.wait_closed()


async def _read_frame(reader: asyncio.StreamReader) -> bytes:
    (length,) = struct.unpack("!H", await reader.readexactly(2))
    return await reader.readexactly(length)
