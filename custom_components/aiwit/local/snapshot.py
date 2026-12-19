"""Stand-in for the vendor's picture storage: receives the snapshot the camera uploads."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import datetime
import logging
import time

from .clients import ClientLimit
from .oss import check_upload, is_jpeg, oss_headers

_LOGGER = logging.getLogger(__name__)

# The firmware ignores any other port.
SNAPSHOT_PORT = 80
_HEAD_LIMIT = 8 * 1024
_REQUEST_TIMEOUT = 20.0
_IDLE_TIMEOUT = 60.0
_MAX_CONNECTIONS = 8
_MAX_PER_HOST = 4
_REASONS = {
    200: "OK",
    400: "Bad Request",
    403: "Forbidden",
    404: "Not Found",
    411: "Length Required",
    413: "Content Too Large",
}


class SnapshotServer:
    """Accepts `PUT /download/<uid>/<YYYYMMDD_HHMMSS>.jpg`.

    `on_picture` gets the camera, the time in the file name and the JPEG. Nothing of the
    request becomes a file name.
    """

    def __init__(
        self,
        *,
        accepts: Callable[[str], bool],
        on_picture: Callable[[str, datetime, bytes], None],
        host: str = "0.0.0.0",
        port: int = SNAPSHOT_PORT,
        timeout: float = _REQUEST_TIMEOUT,
    ) -> None:
        self._accepts = accepts
        self._on_picture = on_picture
        self._host = host
        self._port = port
        self._timeout = timeout
        self._server: asyncio.Server | None = None
        self._clients = ClientLimit(_MAX_CONNECTIONS, _MAX_PER_HOST)

    async def start(self) -> None:
        """Bind the port. Raises OSError if it is taken."""
        self._server = await asyncio.start_server(
            self._serve, self._host, self._port, limit=_HEAD_LIMIT
        )

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            self._server = None
        await self._clients.cancel()

    async def _serve(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        if not self._clients.admit(writer):
            writer.close()
            return
        try:
            while await self._serve_request(reader, writer):
                pass
        except (OSError, EOFError, asyncio.LimitOverrunError) as err:
            _LOGGER.debug("Snapshot connection dropped: %r", err)
            writer.transport.abort()
        finally:
            self._clients.release()
            writer.close()

    async def _serve_request(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> bool:
        """Answer one request; tell whether another one may follow."""
        async with asyncio.timeout(_IDLE_TIMEOUT):
            first = await reader.read(1)
        if not first:
            return False
        async with asyncio.timeout(self._timeout):
            started = time.monotonic()
            head = first + await reader.readuntil(b"\r\n\r\n")
            request, *lines = head.decode("latin-1").split("\r\n")
            headers = {
                name.strip().lower(): value.strip()
                for name, _, value in (line.partition(":") for line in lines)
            }
            method, _, rest = request.partition(" ")
            path = rest.partition(" ")[0]
            status, uid, named = check_upload(
                method,
                path,
                headers.get("content-length"),
                self._accepts,
            )
            if status != 200:
                await self._refuse(writer, status)
                return False
            picture = await reader.readexactly(int(headers["content-length"]))
            if not is_jpeg(picture):
                await self._refuse(writer, 400)
                return False
            # The camera can reset the connection before it has read the answer.
            try:
                self._on_picture(uid, named, picture)
            except Exception:
                _LOGGER.exception("Snapshot callback failed")
            headers = await asyncio.get_running_loop().run_in_executor(
                None, oss_headers, picture, time.monotonic() - started
            )
            writer.write(
                (
                    "HTTP/1.1 200 OK\r\nContent-Length: 0\r\nConnection: keep-alive\r\n"
                    + "".join(f"{name}: {value}\r\n" for name, value in headers.items())
                    + "\r\n"
                ).encode()
            )
            await writer.drain()
        return True

    @staticmethod
    async def _refuse(writer: asyncio.StreamWriter, status: int) -> None:
        writer.write(
            f"HTTP/1.1 {status} {_REASONS[status]}\r\n"
            "Content-Length: 0\r\nConnection: close\r\n\r\n".encode()
        )
        await writer.drain()
