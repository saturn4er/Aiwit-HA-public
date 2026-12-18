"""Lifecycle of the full-local servers inside Home Assistant."""

from __future__ import annotations

from collections.abc import Callable
import logging
import socket

from homeassistant.components import persistent_notification
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryNotReady, HomeAssistantError

from ..const import DOMAIN
from ..coordinator import AiwitCoordinator
from ..live import RTSP_PATH, LiveView
from .control import CameraHello, ControlServer, ServerConfig
from .dns import DnsServer
from .media import MediaReceiver
from .rtsp import RtspServer

_LOGGER = logging.getLogger(__name__)

DATA_LOCAL_OWNER = f"{DOMAIN}_local_owner"
DNS_PORT = 53

_KINDS = {"tcp": socket.SOCK_STREAM, "udp": socket.SOCK_DGRAM}


def find_blocked_ports(ports: list[str]) -> list[str]:
    """Return the ports, written as ``53/udp``, that cannot be opened."""
    blocked = []
    for port in ports:
        number, kind = port.split("/")
        with socket.socket(socket.AF_INET, _KINDS[kind]) as sock:
            if kind == "tcp":
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.bind(("0.0.0.0", int(number)))
            except OSError:
                blocked.append(port)
    return blocked


class LocalServer(LiveView):
    """Runs the DNS, control, media and RTSP servers for one config entry."""

    def __init__(
        self,
        hass: HomeAssistant,
        coordinator: AiwitCoordinator,
        *,
        owner: str,
        config: ServerConfig,
        camera_host: str,
        upstream_dns: str,
        rtsp_port: int,
        rtsp_lan: bool,
        max_watch_minutes: int,
        dns_server: bool,
        expected_uid: str | None,
        on_pair: Callable[[str], None] | None,
        can_pair: Callable[[str], bool],
    ) -> None:
        super().__init__(hass, max_watch_minutes)
        self._coordinator = coordinator
        self._owner = owner
        self._uid = expected_uid
        self._on_pair = on_pair
        self._can_pair = can_pair
        self._started: list[DnsServer | ControlServer | MediaReceiver | RtspServer] = []
        self.rtsp_url = f"rtsp://127.0.0.1:{rtsp_port}{RTSP_PATH}"

        self.pending_volume: int | None = None

        self._control = ControlServer(
            config,
            on_hello=self._on_hello,
            on_properties=self._on_properties,
            on_disconnect=self._on_disconnect,
            on_property_set=self._on_property_set,
            expected_uid=expected_uid,
            can_pair=can_pair,
        )

        self._servers: list[tuple] = [
            (
                "RTSP server",
                [f"{rtsp_port}/tcp"],
                RtspServer(
                    self.hub,
                    host="0.0.0.0" if rtsp_lan else "127.0.0.1",
                    port=rtsp_port,
                    path=RTSP_PATH,
                    on_demand=self.request_wake,
                ),
            ),
            (
                "media receiver",
                [
                    f"{config.video_port}/udp",
                    f"{config.audio_port}/udp",
                    f"{config.speak_port}/udp",
                ],
                MediaReceiver(
                    pk=config.pk.encode("ascii"),
                    on_video=self._on_video,
                    video_port=config.video_port,
                    audio_port=config.audio_port,
                    speak_port=config.speak_port,
                ),
            ),
            (
                "control server",
                [
                    f"{config.http_port}/tcp",
                    f"{config.cmd_port}/tcp",
                    f"{config.udp_port}/udp",
                    f"{config.stun_port}/udp",
                    f"{config.p2p_enc_port}/udp",
                ],
                self._control,
            ),
        ]
        # DNS comes last: the camera is only redirected here once everything else listens.
        if dns_server:
            self._servers.append(
                (
                    "DNS server",
                    [f"{DNS_PORT}/udp", f"{DNS_PORT}/tcp"],
                    DnsServer(
                        spoof_host=camera_host,
                        answer_ip=config.advertise_ip,
                        upstream=upstream_dns,
                        port=DNS_PORT,
                    ),
                )
            )

    async def async_start(self) -> None:
        """Start every server, or none of them."""
        owner = self._hass.data.setdefault(DATA_LOCAL_OWNER, self._owner)
        if owner != self._owner:
            raise ConfigEntryNotReady(
                "Full-local mode is already used by another Aiwit entry"
            )
        for name, ports, server in self._servers:
            self._started.append(server)
            try:
                await server.start()
            except OSError as err:
                await self.async_stop()
                blocked = ", ".join(find_blocked_ports(ports) or ports)
                raise ConfigEntryNotReady(
                    f"Full-local mode: the {name} cannot listen on port {blocked}: {err}"
                ) from err
            except BaseException:
                await self.async_stop()
                raise

    async def async_stop(self) -> None:
        """Stop every started server and release its ports."""
        while self._started:
            server = self._started.pop()
            try:
                await server.stop()
            except Exception:  # noqa: BLE001
                _LOGGER.exception("Error while stopping %s", type(server).__name__)
        self._stop_checks()
        if self._hass.data.get(DATA_LOCAL_OWNER) == self._owner:
            del self._hass.data[DATA_LOCAL_OWNER]

    @callback
    def _wake_camera(self) -> None:
        self._control.request_wake()

    @callback
    def _end_session(self) -> None:
        self._control.end_session()

    async def async_set_ring_volume(self, value: int) -> None:
        """Change the volume now, or when the sleeping camera registers the next time."""
        if self._uid is None or not self._control.connected:
            self.pending_volume = value
            return
        self.pending_volume = None
        await self._async_send_volume(self._uid, value)

    async def _async_send_volume(self, uid: str, value: int) -> None:
        async def _send() -> None:
            self._control.set_ring_volume(value)

        await self._coordinator.async_change_ring_volume(uid, value, _send)

    async def _async_send_pending_volume(self, uid: str, value: int) -> None:
        try:
            await self._async_send_volume(uid, value)
        except HomeAssistantError as err:
            persistent_notification.async_create(
                self._hass,
                f"The ring volume was not changed to {value}: {err}",
                title="Aiwit: ring volume",
                notification_id=f"{DOMAIN}_ring_volume_{self._owner}",
            )

    @callback
    def _on_property_set(self, uid: str, values: dict, ok: bool) -> None:
        if uid == self._uid:
            self._coordinator.async_property_set(uid, values, ok)
            self._keep_ring_volume(uid)

    @callback
    def _keep_ring_volume(self, uid: str) -> None:
        device = self._coordinator.devices.get(uid)
        if device and device.ring_volume is not None:
            self._control.ring_volume = device.ring_volume

    @callback
    def _on_hello(self, hello: CameraHello) -> None:
        if self._uid is None:
            if not self._can_pair(hello.uid):
                return
            self._uid = hello.uid
        elif hello.uid != self._uid:
            _LOGGER.warning(
                "Full-local mode serves one camera only, ignoring %s", hello.uid
            )
            return
        if self._on_pair:
            on_pair, self._on_pair = self._on_pair, None
            on_pair(hello.uid)
        self._start_session(hello.wakeup_type)
        self._coordinator.async_local_hello(
            hello.uid,
            wakeup_type=hello.wakeup_type,
            firmware=hello.firmware,
            mac=hello.mac,
            raw=hello.raw,
        )
        if self.pending_volume is not None:
            value, self.pending_volume = self.pending_volume, None
            self._coordinator.async_create_task(
                self._async_send_pending_volume(hello.uid, value)
            )

    @callback
    def _on_properties(self, uid: str, props: dict) -> None:
        if uid == self._uid:
            self._coordinator.async_local_properties(uid, props)
            self._keep_ring_volume(uid)

    @callback
    def _on_disconnect(self, uid: str) -> None:
        if uid == self._uid:
            self._in_session = False
            self._coordinator.async_local_disconnect(uid)
