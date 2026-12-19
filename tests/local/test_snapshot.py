import asyncio
from datetime import datetime
import hashlib

import pytest
from local import clients
from local.oss import MAX_PICTURE, crc64
from local.snapshot import SnapshotServer
from test_control import UID, free_ports

FRAME = b"\xff\xc0\x00\x0b\x08\x01\x20\x01\x60\x01\x01\x11\x00"
SCAN = b"\xff\xda\x00\x08\x01\x01\x00\x00\x3f\x00" + b"picture" * 500
JPEG = b"\xff\xd8\xff\xe0\x00\x04ab" + FRAME + SCAN + b"\xff\xd9" + bytes(30)
PATH = f"/download/{UID}/20261218_030440.jpg"
NAMED = datetime(2026, 12, 18, 3, 4, 40)


class Env:
    def __init__(self, on_picture=None, **options):
        (self.port,) = free_ports(1)
        self.pictures = []
        self.server = SnapshotServer(
            accepts=UID.__eq__,
            on_picture=on_picture or (lambda *picture: self.pictures.append(picture)),
            host="127.0.0.1",
            port=self.port,
            **options,
        )

    async def __aenter__(self):
        await self.server.start()
        self.reader, self.writer = await asyncio.open_connection("127.0.0.1", self.port)
        return self

    async def __aexit__(self, *exc):
        self.writer.close()
        await self.server.stop()

    async def put(self, body=JPEG, path=PATH, method="PUT", length=None):
        length = len(body) if length is None else length
        head = f"{method} {path} HTTP/1.1\r\nHost: x\r\nContent-Length: {length}\r\n\r\n"
        self.writer.write(head.encode() + body)
        answer = await asyncio.wait_for(self.reader.readuntil(b"\r\n\r\n"), 2)
        status, *lines = answer.decode().split("\r\n")
        return int(status.split()[1]), dict(
            line.split(": ", 1) for line in lines if line
        )


def test_crc64_check_value():
    assert crc64(b"123456789") == 0x995DC9BBDF1939FA


@pytest.mark.asyncio
async def test_pictures_are_accepted_on_one_connection():
    async with Env() as env:
        for _ in range(2):
            status, headers = await env.put()
            assert status == 200
            assert headers["ETag"] == f'"{hashlib.md5(JPEG).hexdigest().upper()}"'
            assert headers["Content-Length"] == "0"
            assert headers["Connection"] == "keep-alive"
        assert env.pictures == [(UID, NAMED, JPEG)] * 2


@pytest.mark.parametrize(
    ("request_", "status"),
    [
        ({"method": "GET"}, 404),
        ({"path": f"/download/{UID}/../../x.jpg"}, 404),
        ({"path": f"/download/{UID}/20261218_030440.png"}, 404),
        ({"path": f"/download/{UID}/20261318_030440.jpg"}, 404),
        ({"path": "/download/EKDB_OTHER/20261218_030440.jpg"}, 403),
        ({"length": MAX_PICTURE + 1}, 413),
        ({"length": "9" * 5000}, 413),
        ({"length": "-1"}, 411),
        ({"body": b"<html></html>"}, 400),
        ({"body": JPEG[:200]}, 400),
        ({"body": JPEG.replace(FRAME, b"")}, 400),
        ({"body": JPEG.replace(b"\x01\x20\x01\x60", bytes(4))}, 400),
        ({"body": b"\xff\xd8\xff\xe0" + b"x" * 300 + b"\xff\xd9"}, 400),
    ],
)
@pytest.mark.asyncio
async def test_everything_else_is_refused(request_, status):
    async with Env() as env:
        assert (await env.put(**request_))[0] == status
        assert env.pictures == []


@pytest.mark.asyncio
async def test_failing_consumer_does_not_fail_the_upload():
    def _fail(*picture):
        raise ValueError

    async with Env(on_picture=_fail) as env:
        assert (await env.put())[0] == (await env.put())[0] == 200


@pytest.mark.asyncio
async def test_connections_of_one_host_are_limited():
    async with Env() as env:
        others = [await asyncio.open_connection("127.0.0.1", env.port) for _ in range(4)]
        assert await asyncio.wait_for(others[-1][0].read(), 2) == b""
        others[0][1].close()
        await asyncio.sleep(0.05)
        env.reader, env.writer = await asyncio.open_connection("127.0.0.1", env.port)
        assert (await env.put())[0] == 200
        for _, writer in others:
            writer.close()


@pytest.mark.asyncio
async def test_slow_upload_is_dropped():
    async with Env(timeout=0.1) as env:
        with pytest.raises((asyncio.IncompleteReadError, ConnectionError)):
            await env.put(length=len(JPEG) + 1)
        assert env.pictures == []


@pytest.mark.asyncio
async def test_clients_outside_the_network_are_refused(monkeypatch):
    monkeypatch.setattr(clients, "is_local_client", lambda ip: False)
    async with Env() as env:
        with pytest.raises((asyncio.IncompleteReadError, ConnectionError)):
            await env.put()
        assert env.pictures == []


@pytest.mark.asyncio
async def test_taken_port_is_an_error():
    async with Env() as env:
        other = SnapshotServer(
            accepts=UID.__eq__,
            on_picture=None,
            host="127.0.0.1",
            port=env.port,
        )
        with pytest.raises(OSError):
            await other.start()


@pytest.mark.asyncio
async def test_picture_is_kept_if_the_answer_cannot_be_sent(monkeypatch):
    async def _fail(_writer):
        raise ConnectionResetError

    async with Env() as env:
        monkeypatch.setattr(asyncio.StreamWriter, "drain", _fail)
        with pytest.raises((asyncio.IncompleteReadError, ConnectionError)):
            await env.put()
            await env.reader.readexactly(1)
        assert env.pictures == [(UID, NAMED, JPEG)]
