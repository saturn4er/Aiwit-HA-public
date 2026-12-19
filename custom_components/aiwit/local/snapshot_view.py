"""Receives the camera's upload on Home Assistant's own web server."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import datetime
import logging
import time

from aiohttp import web
from homeassistant.components.http import HomeAssistantView
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.http import KEY_HASS

from .dns import is_local_client
from .oss import check_upload, is_jpeg, oss_headers

_LOGGER = logging.getLogger(__name__)

DATA_SNAPSHOT_SINK = "aiwit_snapshot_sink"
_TIMEOUT = 20.0

# Tells whether a camera is paired, and takes its picture.
SnapshotSink = tuple[Callable[[str], bool], Callable[[str, datetime, bytes], None]]


@callback
def async_register_view(hass: HomeAssistant) -> None:
    """Register the view once; it serves the sink stored in hass.data."""
    if DATA_SNAPSHOT_SINK not in hass.data:
        hass.data[DATA_SNAPSHOT_SINK] = None
        hass.http.register_view(SnapshotView())


class SnapshotView(HomeAssistantView):
    """`PUT /download/<uid>/<YYYYMMDD_HHMMSS>.jpg`, as the camera sends it to its storage.

    The camera cannot authenticate. Only the paired camera on the local network is
    accepted; behind a proxy that Home Assistant trusts, the forwarded address counts.
    """

    url = "/download/{uid}/{name}"
    name = "api:aiwit:snapshot"
    requires_auth = False

    async def put(self, request: web.Request, uid: str, name: str) -> web.Response:
        started = time.monotonic()
        sink: SnapshotSink | None = request.app[KEY_HASS].data.get(DATA_SNAPSHOT_SINK)
        if sink is None or not request.remote or not is_local_client(request.remote):
            return web.Response(status=403)
        accepts, on_picture = sink
        status, uid, named = check_upload(
            "PUT",
            request.path,
            request.headers.get("Content-Length"),
            accepts,
        )
        if status != 200:
            return web.Response(status=status)
        try:
            async with asyncio.timeout(_TIMEOUT):
                picture = await request.content.readexactly(request.content_length)
        except (TimeoutError, asyncio.IncompleteReadError):
            return web.Response(status=400)
        if not is_jpeg(picture):
            return web.Response(status=400)
        headers = await request.app[KEY_HASS].async_add_executor_job(
            oss_headers, picture, time.monotonic() - started
        )
        try:
            on_picture(uid, named, picture)
        except Exception:
            _LOGGER.exception("Snapshot callback failed")
        return web.Response(status=200, headers=headers)
