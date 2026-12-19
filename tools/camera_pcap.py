"""Read the camera's IPv4 traffic from a pcap file, with the standard library only."""

from __future__ import annotations

import struct
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

TCP, UDP = 6, 17
# Link type: length of the header in front of the IPv4 packet.
_LINK_HEADERS = {1: 14, 12: 0, 101: 0, 113: 16, 276: 20}
_MAGIC = {
    b"\xd4\xc3\xb2\xa1": ("<", 1e6),
    b"\x4d\x3c\xb2\xa1": ("<", 1e9),
    b"\xa1\xb2\xc3\xd4": (">", 1e6),
    b"\xa1\xb2\x3c\x4d": (">", 1e9),
}


@dataclass(frozen=True)
class Packet:
    time: float
    protocol: int
    source: tuple[str, int]
    target: tuple[str, int]
    payload: bytes
    sequence: int = 0

    @property
    def flow(self) -> tuple:
        return self.source, self.target


def read_packets(path: Path) -> Iterator[Packet]:
    """Yield the TCP and UDP packets that carry data. A cut last record is ignored."""
    data = path.read_bytes()
    if data[:4] not in _MAGIC:
        raise ValueError(f"{path} is not a pcap file")
    order, fraction = _MAGIC[data[:4]]
    link = struct.unpack_from(order + "I", data, 20)[0]
    if link not in _LINK_HEADERS:
        raise ValueError(f"{path} has the unsupported link type {link}")
    position = 24
    while position + 16 <= len(data):
        seconds, part, size, _ = struct.unpack_from(order + "IIII", data, position)
        position += 16
        frame = data[position : position + size]
        position += size
        if len(frame) < size:
            return
        packet = _parse(frame[_LINK_HEADERS[link] :], seconds + part / fraction)
        if packet is not None and packet.payload:
            yield packet


def _parse(ip: bytes, time: float) -> Packet | None:
    if len(ip) < 28 or ip[0] >> 4 != 4 or ip[9] not in (TCP, UDP):
        return None
    header = (ip[0] & 15) * 4
    length = struct.unpack_from(">H", ip, 2)[0]
    body = ip[header:length]
    if len(body) < (20 if ip[9] == TCP else 8):
        return None
    ports = struct.unpack_from(">HH", body)
    sequence, offset = 0, 8
    if ip[9] == TCP:
        sequence, offset = struct.unpack_from(">I", body, 4)[0], (body[12] >> 4) * 4
    source, target = (".".join(map(str, ip[i : i + 4])) for i in (12, 16))
    return Packet(
        time, ip[9], (source, ports[0]), (target, ports[1]), body[offset:], sequence
    )


class StreamCutter:
    """Returns the bytes of a TCP direction that were not seen in earlier segments."""

    def __init__(self) -> None:
        self._next: int | None = None

    def feed(self, packet: Packet) -> bytes:
        skip = 0
        if self._next is not None:
            skip = (self._next - packet.sequence) & 0xFFFFFFFF
            if skip >= 0x80000000:
                skip = 0
        fresh = packet.payload[skip:]
        if fresh:
            self._next = (packet.sequence + len(packet.payload)) & 0xFFFFFFFF
        return fresh
