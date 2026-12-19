"""Lifecycle of the full-local servers inside Home Assistant."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import datetime, timedelta
import logging
import socket
import time
from typing import Any, NamedTuple

from homeassistant.components import persistent_notification
from homeassistant.core import CALLBACK_TYPE, HassJob, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryNotReady, HomeAssistantError
from homeassistant.helpers.event import async_call_later, async_track_time_interval
from homeassistant.util import dt as dt_util

from ..const import CHANGE_WAKE_DELAY, COMMAND_WAKE_TIMEOUT, DOMAIN
from ..coordinator import AiwitCoordinator
from ..issues import async_set_issue
from ..keyframe import async_to_jpeg
from ..live import RTSP_PATH, SLEEP_RETRY_CHECKS, LiveView
from ..texts import async_text
from .control import CameraHello, ControlServer, ServerConfig
from .dns import DnsServer, is_local_client
from .media import MediaReceiver, VideoPacket
from .oss import STORAGE_HOSTS, UPLOAD_HOST
from .pictures import MOTION, RING, EventPictures
from .rtsp import RtspServer
from .snapshot import SNAPSHOT_PORT, SnapshotServer
from .snapshot_view import DATA_SNAPSHOT_SINK, async_register_view

_LOGGER = logging.getLogger(__name__)

DATA_LOCAL_OWNER = f"{DOMAIN}_local_owner"
DNS_PORT = 53

# What a camera is woken for without its video.
FOR_CHANGES = "changes"
FOR_FORMAT = "format"

# The camera uploads the picture of an event 10 to 30 s after its registration.
UPLOAD_GRACE_CHECKS = 35
# An upload that is under way can arrive after the camera has closed its session.
UPLOAD_AFTER_DISCONNECT = 5
# Seconds between two checks of a storage host that does not lead here.
STORAGE_CHECK_INTERVAL = 900
CAMERA_CHECK_INTERVAL = timedelta(seconds=30)
# Checks after the start until a camera that has never been heard counts as out of reach.
CAMERA_SILENT_CHECKS = 6
# Checks without a sign of the camera until the user is told.
CAMERA_LOST_CHECKS = 30
# What the camera reports as the reason of its start after a crash.
CRASH_REASON = 16
# Starts without a crash after which the repair issue goes away.
CLEAN_STARTS = 3

# A session that has done its work ends after this many more checks.
DONE_GRACE_CHECKS = 3

_KINDS = {"tcp": socket.SOCK_STREAM, "udp": socket.SOCK_DGRAM}


def required_ports(rtsp_port: int, dns_server: bool) -> list[str]:
    """Return the ports, written as ``53/udp``, that the full-local mode cannot do without."""
    config = ServerConfig(advertise_ip="")
    tcp = [rtsp_port, config.http_port, config.cmd_port]
    udp = [
        config.udp_port,
        config.p2p_port,
        config.stun_port,
        config.p2p_enc_port,
        config.video_port,
        config.audio_port,
        config.speak_port,
    ]
    if dns_server:
        tcp.append(DNS_PORT)
        udp.append(DNS_PORT)
    return [f"{port}/tcp" for port in tcp] + [f"{port}/udp" for port in udp]


class BlockedPorts(NamedTuple):
    """Ports, written as ``53/udp``, that cannot be opened."""

    in_use: list[str]
    # Home Assistant lacks the right to open them.
    forbidden: list[str]


def find_blocked_ports(ports: list[str]) -> BlockedPorts:
    """Try to open the ports, and tell why some of them cannot be opened."""
    blocked = BlockedPorts([], [])
    for port in ports:
        number, kind = port.split("/")
        with socket.socket(socket.AF_INET, _KINDS[kind]) as sock:
            if kind == "tcp":
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.bind(("0.0.0.0", int(number)))
            except PermissionError:
                blocked.forbidden.append(port)
            except OSError:
                blocked.in_use.append(port)
    return blocked


async def async_resolve(hass: HomeAssistant, host: str) -> set[str]:
    """Return the IPv4 addresses of a name as Home Assistant sees them."""
    try:
        found = await hass.loop.getaddrinfo(host, None, family=socket.AF_INET)
    except OSError:
        return set()
    return {item[4][0] for item in found}


DNS_SERVER = "DNS server"


class LocalServer(LiveView):
    """Runs the DNS, control, media and RTSP servers for one config entry."""

    _video_grace_checks = 20
    # The first key frames of a session can be dark: the exposure takes about a second.
    _exposure_time = 1.0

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
        event_pictures: bool,
        proxy_port_80: bool,
        storage_confirmed: bool,
        motion_picture_interval: int,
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
        self._started: list[
            DnsServer | ControlServer | MediaReceiver | RtspServer | SnapshotServer
        ] = []
        self.rtsp_url = f"rtsp://127.0.0.1:{rtsp_port}{RTSP_PATH}"

        # Values to send when the camera registers the next time.
        self.pending: dict[str, int] = {}
        # Values of `pending` that were sent and that the camera has yet to confirm.
        self._sending: dict[str, int] = {}
        # Changes that the camera has yet to answer.
        self._changes_sent = 0
        # Runs while the changes pause, and then while the camera is woken for them.
        self._unsub_change_timer: CALLBACK_TYPE | None = None
        self._quiet_wakes: set[str] = set()
        self._told_to_wait = False
        self._pictures = EventPictures(
            enabled=event_pictures, motion_interval=motion_picture_interval * 60
        )
        self._registered = asyncio.Event()
        # Whether the session was opened for a command, without video.
        self._is_quiet = False
        self._first_keyframe: float | None = None
        self._picture_only = False
        self._event_pictures = event_pictures
        self._proxy_port_80 = proxy_port_80
        self._dns_server = dns_server
        self._advertise_ip = config.advertise_ip
        self._storage_confirmed = storage_confirmed
        # Whether an upload that reaches this host also reaches the integration.
        self._can_receive = False
        # Whether the camera is told to upload the pictures of its events.
        self._uploads = False
        self._stopped = False
        self._unsub_storage_check: CALLBACK_TYPE | None = None
        self._unsub_camera_check: CALLBACK_TYPE | None = None
        self._silent_checks = 0
        self._clean_starts = 0
        self._camera_host = camera_host
        # When the ring or motion that opened the current session was.
        self._event_time: datetime | None = None
        self._has_upload = False
        self._unsub_fallback: CALLBACK_TYPE | None = None
        # The camera can go on uploading for some sessions after the pictures have been
        # turned off. The receiver then takes the uploads and drops them.
        self._snapshots = (
            SnapshotServer(
                accepts=self._is_our_camera,
                on_picture=self._on_snapshot,
            )
            if not self._is_port_80_served
            else None
        )

        media = MediaReceiver(
            on_video=self._on_video,
            on_audio=self.hub.push_audio,
            video_port=config.video_port,
            audio_port=config.audio_port,
            speak_port=config.speak_port,
        )
        self._control = ControlServer(
            config,
            on_key=media.set_key,
            on_hello=self._on_hello,
            on_properties=self._on_properties,
            on_disconnect=self._on_disconnect,
            on_property_set=self._on_property_set,
            on_card_formatted=self._on_card_formatted,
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
                    audio=True,
                ),
            ),
            (
                "media receiver",
                [
                    f"{config.video_port}/udp",
                    f"{config.audio_port}/udp",
                    f"{config.speak_port}/udp",
                ],
                media,
            ),
            (
                "control server",
                [
                    f"{config.http_port}/tcp",
                    f"{config.cmd_port}/tcp",
                    f"{config.udp_port}/udp",
                    f"{config.p2p_port}/udp",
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
                    DNS_SERVER,
                    [f"{DNS_PORT}/udp", f"{DNS_PORT}/tcp"],
                    DnsServer(
                        # The camera asks a public HTTP DNS server for a name without
                        # an answer, and would upload to the real storage.
                        hosts=(camera_host, *STORAGE_HOSTS),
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
        async_register_view(self._hass)
        self._hass.data[DATA_SNAPSHOT_SINK] = (self._is_our_camera, self._on_snapshot)
        # The camera is told about the receiver only once it listens.
        await self._async_start_snapshots()
        is_wanted = self._event_pictures and self._can_receive
        self._uploads = is_wanted and (self._dns_server or self._storage_confirmed)
        self._control.uploads = self._uploads
        for name, ports, server in self._servers:
            self._started.append(server)
            try:
                await server.start()
            except OSError as err:
                await self.async_stop()
                found = find_blocked_ports(ports)
                blocked = ", ".join([*found.in_use, *found.forbidden] or ports)
                if name == DNS_SERVER:
                    self._set_port_issue(DNS_PORT, err)
                raise ConfigEntryNotReady(
                    f"Full-local mode: the {name} cannot listen on port {blocked}: {err}"
                ) from err
            except BaseException:
                await self.async_stop()
                raise
        self._set_port_issue(DNS_PORT, None)
        self._unsub_camera_check = async_track_time_interval(
            self._hass, self._check_camera, CAMERA_CHECK_INTERVAL, cancel_on_shutdown=True
        )
        if is_wanted and not self._uploads:
            self._check_storage()

    @callback
    def _set_port_issue(self, port: int, error: OSError | None) -> None:
        """Tell the user why a port cannot be opened."""
        is_forbidden = isinstance(error, PermissionError)
        for key, active in (
            (f"port_{port}_busy", error is not None and not is_forbidden),
            (f"port_{port}_forbidden", is_forbidden),
        ):
            async_set_issue(self._hass, self._owner, key, active)

    @property
    def _is_port_80_served(self) -> bool:
        """Whether Home Assistant gets the uploads on its own web server."""
        http = self._hass.http
        return self._proxy_port_80 or (
            http.server_port == SNAPSHOT_PORT and not http.ssl_certificate
        )

    async def _async_start_snapshots(self) -> None:
        """Open port 80; without it the pictures come from the video."""
        error: OSError | None = None
        if self._snapshots:
            try:
                await self._snapshots.start()
                self._started.append(self._snapshots)
            except OSError as err:
                error = err
                if self._event_pictures:
                    _LOGGER.warning(
                        "Port %d cannot be opened, so the camera cannot upload the "
                        "pictures of its events and is woken for them: %s",
                        SNAPSHOT_PORT,
                        err,
                    )
        self._can_receive = error is None
        self._set_port_issue(SNAPSHOT_PORT, error if self._event_pictures else None)

    @callback
    def _check_camera(self, _now: datetime) -> None:
        """Follow whether the camera is in reach, and tell the user if it is not."""
        is_heard = self._control.is_camera_heard
        self._silent_checks = 0 if is_heard else self._silent_checks + 1
        if self._uid:
            device = self._coordinator.devices.get(self._uid)
            is_known = device is not None and device.reachable is not None
            if is_heard or is_known or self._silent_checks >= CAMERA_SILENT_CHECKS:
                self._coordinator.async_set_reachable(self._uid, is_heard)
        if is_heard or self._silent_checks >= CAMERA_LOST_CHECKS:
            self._set_camera_issue(not is_heard)

    @callback
    def _set_camera_issue(self, active: bool) -> None:
        async_set_issue(
            self._hass,
            self._owner,
            "no_camera",
            active,
            host=self._camera_host,
            ip=self._advertise_ip,
        )

    @callback
    def _check_storage(self, _now: datetime | None = None) -> None:
        self._unsub_storage_check = None
        self._coordinator.async_create_task(self._async_check_storage())

    async def _async_check_storage(self) -> None:
        """Let the camera upload once the router sends its uploads here.

        Until then an upload would go to the real storage on the internet.
        """
        addresses = await async_resolve(self._hass, UPLOAD_HOST)
        if self._stopped or self._uploads:
            return
        if self._proxy_port_80:
            reaches_us = any(map(is_local_client, addresses))
        else:
            reaches_us = addresses == {self._advertise_ip}
        if reaches_us:
            self._allow_uploads()
            return
        self._set_storage_issue(True)
        self._unsub_storage_check = async_call_later(
            self._hass,
            STORAGE_CHECK_INTERVAL,
            HassJob(self._check_storage, cancel_on_shutdown=True),
        )

    @callback
    def _allow_uploads(self) -> None:
        self._uploads = self._control.uploads = True
        if self._unsub_storage_check:
            self._unsub_storage_check()
            self._unsub_storage_check = None
        self._set_storage_issue(False)

    @callback
    def _set_storage_issue(self, active: bool) -> None:
        async_set_issue(
            self._hass,
            self._owner,
            "storage_host",
            active,
            host=UPLOAD_HOST,
            ip=self._advertise_ip,
        )

    @property
    def diagnostics(self) -> dict[str, Any]:
        return {
            "is_paired": self._uid is not None,
            "is_connected": self._control.connected,
            "is_heard": self._control.is_camera_heard,
            "is_streaming": self.hub.is_live,
            "uploads": self._uploads,
            "receives_on_port_80": self._snapshots in self._started,
            "pending_changes": dict(self.pending),
        }

    async def async_stop(self) -> None:
        """Stop every started server and release its ports."""
        self._stopped = True
        while self._started:
            server = self._started.pop()
            try:
                await server.stop()
            except Exception:  # noqa: BLE001
                _LOGGER.exception("Error while stopping %s", type(server).__name__)
        self._stop_checks()
        self._cancel_fallback()
        self._dismiss_wait_notice()
        self._cancel_change_timer()
        for cancel in (self._unsub_storage_check, self._unsub_camera_check):
            if cancel:
                cancel()
        self._unsub_storage_check = self._unsub_camera_check = None
        if self._hass.data.get(DATA_SNAPSHOT_SINK):
            self._hass.data[DATA_SNAPSHOT_SINK] = None
        if self._hass.data.get(DATA_LOCAL_OWNER) == self._owner:
            del self._hass.data[DATA_LOCAL_OWNER]

    @callback
    def request_wake(self) -> bool:
        expected = super().request_wake()
        if expected:
            self._picture_only = False
            self._control.streams = True
        return expected

    @callback
    def _wake_camera(self) -> None:
        self._control.request_wake()

    @property
    def _wants_video(self) -> bool:
        """Whether somebody watches who may still get video."""
        return (
            self._is_watched and not self._watch_expired and not self._cooldown_checks
        )

    @callback
    def _wake_quietly(self, reason: str) -> None:
        """Wake the camera without video, unless somebody waits for its video."""
        joins_video = self._control.is_waking and self._control.streams
        self._quiet_wakes.add(reason)
        self._control.streams = self._wants_video or joins_video
        self._wake_camera()

    @callback
    def _drop_quiet_wake(self, reason: str) -> None:
        self._quiet_wakes.discard(reason)
        if not self._quiet_wakes:
            self._control.streams = True

    @property
    def _awaits_upload(self) -> bool:
        """Whether the session belongs to an event that the camera has yet to upload."""
        return self._uploads and self._is_visit and not self._has_upload

    @property
    def _viewer_grace_checks(self) -> int:
        return UPLOAD_GRACE_CHECKS if self._awaits_upload else super()._viewer_grace_checks

    def _visit_grace_checks(self, watched: bool) -> int:
        if self._awaits_upload and not watched:
            return UPLOAD_GRACE_CHECKS
        return super()._visit_grace_checks(watched)

    @callback
    def _check_viewers(self, now: datetime) -> None:
        if (
            self._in_session
            and self._picture_only
            and not self._is_visit
            and not self._pictures.is_wanted
        ):
            self._finish_unwatched()
        super()._check_viewers(now)

    @callback
    def _finish_unwatched(self) -> None:
        """End the session shortly unless somebody watches."""
        self._checks_without_viewer = max(
            self._checks_without_viewer, self._viewer_grace_checks - DONE_GRACE_CHECKS
        )

    @callback
    def _cancel_fallback(self) -> None:
        if self._unsub_fallback:
            self._unsub_fallback()
            self._unsub_fallback = None

    @callback
    def _on_no_upload(self, _now: datetime) -> None:
        self._unsub_fallback = None
        if not self._in_session and self._pictures.worth_a_wake:
            self._wake_after_visit(self._is_watched)

    @callback
    def _wants_wake_after_visit(self) -> bool:
        return self._pictures.worth_a_wake

    @callback
    def _wake_after_visit(self, watched: bool) -> None:
        self._pictures.woken()
        self._picture_only = not watched
        self._control.streams = True
        self._wake_camera()

    @callback
    def _on_video(self, pkt: VideoPacket) -> None:
        previous = self.hub.last_keyframe
        super()._on_video(pkt)
        keyframe = self.hub.last_keyframe
        if keyframe is None or keyframe is previous:
            return
        now = time.monotonic()
        if self._first_keyframe is None:
            self._first_keyframe = now
        if now - self._first_keyframe < self._exposure_time:
            return
        if event := self._pictures.take():
            self._coordinator.async_create_task(
                self._async_publish_keyframe(*event, keyframe)
            )
            if self._picture_only:
                self._checks_without_viewer = self._viewer_grace_checks

    async def _async_publish_keyframe(
        self, kind: str, when: datetime, keyframe: bytes
    ) -> None:
        jpeg = await async_to_jpeg(self._hass, keyframe)
        if jpeg and not self._pictures.is_uploaded(when):
            await self._coordinator.async_event_picture(self._uid, kind, when, jpeg)

    @callback
    def _is_our_camera(self, uid: str) -> bool:
        return self._uid is not None and uid == self._uid

    @callback
    def _on_snapshot(self, uid: str, named: datetime, jpeg: bytes) -> None:
        """Keep the picture that the camera uploaded as the one of the event it names."""
        if not self._event_pictures:
            _LOGGER.debug("Dropped an uploaded picture, the pictures are turned off")
            return
        if self._can_receive:
            self._allow_uploads()
        event = self._pictures.upload(named)
        if event is None:
            _LOGGER.debug("The uploaded picture belongs to no recent event")
            return
        self.preview = jpeg, self.hub.last_keyframe
        self._coordinator.async_create_task(
            self._coordinator.async_event_picture(uid, *event, jpeg)
        )
        if event[1] == self._event_time:
            self._has_upload = True
        if self._pictures.is_wanted:
            return
        self._cancel_fallback()
        is_needed = self._is_watched or self._is_formatting or self._quiet_wakes
        if self._picture_only and not is_needed:
            self._control.cancel_wake()
        if self._has_upload or self._picture_only:
            self._finish_unwatched()

    @callback
    def _end_session(self) -> None:
        if not self._is_busy:
            self._control.end_session()

    @property
    def _is_busy(self) -> bool:
        """Whether the camera has to stay awake until it has answered."""
        return self._is_formatting or self._changes_sent > 0

    @property
    def _is_formatting(self) -> bool:
        """Whether the camera has to stay awake for its SD card."""
        return self._uid is not None and self._coordinator.is_formatting(self._uid)

    async def async_format_card(self) -> None:
        """Erase the SD card; a sleeping camera is woken first.

        The camera can refuse while it sends video, so it is woken without it unless
        somebody watches.
        """
        try:
            await self._coordinator.async_format_card(self._uid, self._async_send_format)
        finally:
            self._end_quiet_session()

    @callback
    def _end_quiet_session(self) -> None:
        """End a session without video once the camera has answered everything.

        The camera sleeps, or is woken with video for those who came meanwhile.
        """
        if not self._is_quiet or self._is_busy:
            return
        self._is_quiet = False
        self._control.end_session()
        self._checks_without_viewer = self._viewer_grace_checks - SLEEP_RETRY_CHECKS
        if self._wants_video and not self._stopped:
            self._wake_camera()

    @callback
    def _is_video_missing(self, watched: bool) -> bool:
        return not self._is_quiet and super()._is_video_missing(watched)

    async def _async_send_format(self) -> None:
        if not self._control.is_awake:
            self._registered.clear()
            self._wake_quietly(FOR_FORMAT)
            try:
                async with asyncio.timeout(COMMAND_WAKE_TIMEOUT):
                    await self._registered.wait()
            except TimeoutError as err:
                raise ConnectionError("The camera did not wake up") from err
            finally:
                self._drop_quiet_wake(FOR_FORMAT)
        self._control.format_card()

    @callback
    def _on_card_formatted(self, uid: str, answer: dict) -> None:
        if uid == self._uid:
            self._coordinator.async_card_formatted(uid, answer)

    @property
    def pending_volume(self) -> int | None:
        return self._requested("ring_volume")

    def _requested(self, key: str) -> int | None:
        """The value that waits for the camera or for its confirmation."""
        return self.pending.get(key, self._sending.get(key))

    async def async_set_ring_volume(self, value: int) -> None:
        await self.async_set_property("ring_volume", value)

    @property
    def pending_motion_level(self) -> int | None:
        value = self._requested("PIR")
        return None if value is None else value >> 8

    async def async_set_motion_level(self, level: int) -> None:
        await self.async_set_property("PIR", level << 8)

    async def async_set_property(self, key: str, value: int) -> None:
        """Change a property now, or wake the sleeping camera for it shortly."""
        if self._uid is None or not self._control.is_awake:
            if value == self._confirmed(key) and key not in self._sending:
                self.pending.pop(key, None)
            else:
                self.pending[key] = value
            self._plan_change_wake()
            return
        self.pending.pop(key, None)
        await self._async_send_property(self._uid, key, value)

    def _confirmed(self, key: str) -> int | None:
        device = self._coordinator.devices.get(self._uid) if self._uid else None
        if device is None:
            return None
        if key == "PIR":
            return None if device.pir_level is None else device.pir_level << 8
        return device.ring_volume

    @callback
    def _plan_change_wake(self) -> None:
        """Wake the camera once the changes pause; stop waking it if none is left."""
        if not self.pending:
            self._dismiss_wait_notice()
            if self._quiet_wakes == {FOR_CHANGES} and not self._control.streams:
                self._control.cancel_wake()
        elif self._uid:
            self._set_change_timer(CHANGE_WAKE_DELAY, self._wake_for_changes)

    @callback
    def _set_change_timer(
        self, delay: float, action: Callable[[datetime], None]
    ) -> None:
        self._cancel_change_timer()
        self._unsub_change_timer = async_call_later(
            self._hass, delay, HassJob(action, cancel_on_shutdown=True)
        )

    @callback
    def _cancel_change_timer(self) -> None:
        if self._unsub_change_timer:
            self._unsub_change_timer()
            self._unsub_change_timer = None

    @callback
    def _wake_for_changes(self, _now: datetime) -> None:
        self._unsub_change_timer = None
        if not self.pending:
            self._drop_quiet_wake(FOR_CHANGES)
            return
        self._wake_quietly(FOR_CHANGES)
        self._set_change_timer(COMMAND_WAKE_TIMEOUT, self._on_change_wake_failed)

    @callback
    def _on_change_wake_failed(self, _now: datetime) -> None:
        """Leave the changes for the next session."""
        self._unsub_change_timer = None
        self._drop_quiet_wake(FOR_CHANGES)
        if self.pending:
            _LOGGER.warning("The camera did not wake up for a change of its settings")
            self._coordinator.async_create_task(self._async_tell_to_wait())

    async def _async_tell_to_wait(self) -> None:
        """Tell the user that the changes wait for the next session."""
        options = "notification.options"
        title = await async_text(self._hass, "selector", f"{options}.change_waits_title")
        message = await async_text(self._hass, "selector", f"{options}.change_waits")
        if self.pending and not self._stopped:
            self._told_to_wait = True
            persistent_notification.async_create(
                self._hass, message, title=title, notification_id=self._wait_notice_id
            )

    @property
    def _wait_notice_id(self) -> str:
        return f"{DOMAIN}_change_waits_{self._owner}"

    @callback
    def _dismiss_wait_notice(self) -> None:
        if self._told_to_wait:
            self._told_to_wait = False
            persistent_notification.async_dismiss(self._hass, self._wait_notice_id)

    async def _async_send_property(self, uid: str, key: str, value: int) -> None:
        async def _send() -> None:
            self._control.set_property(key, value)

        self._changes_sent += 1
        try:
            await self._coordinator.async_change_property(uid, key, value, _send)
        finally:
            self._changes_sent -= 1
            self._end_quiet_session()

    async def _async_send_pending(self, uid: str, key: str, value: int) -> None:
        try:
            try:
                await self._async_send_property(uid, key, value)
            finally:
                if self._sending.get(key) == value:
                    del self._sending[key]
                self._coordinator.async_update_listeners()
        except HomeAssistantError as err:
            reason = await async_text(
                self._hass, "exceptions", f"{err.translation_key}.message"
            )
            options = "notification.options"
            persistent_notification.async_create(
                self._hass,
                await async_text(
                    self._hass,
                    "selector",
                    f"{options}.change_failed",
                    reason=reason,
                    value=str(value >> 8 if key == "PIR" else value),
                ),
                title=await async_text(
                    self._hass, "selector", f"{options}.change_failed_title"
                ),
                notification_id=f"{DOMAIN}_{key}_{self._owner}",
            )

    @callback
    def _on_property_set(self, uid: str, values: dict, ok: bool) -> None:
        if uid == self._uid:
            self._coordinator.async_property_set(uid, values, ok)
            self._keep_settings(uid)

    @callback
    def _keep_settings(self, uid: str) -> None:
        device = self._coordinator.devices.get(uid)
        if device and device.ring_volume is not None:
            self._control.ring_volume = device.ring_volume
        if device and device.pir_level is not None:
            self._control.motion_level = device.pir_level

    @callback
    def _on_hello(self, hello: CameraHello) -> None:
        if self._uid is None:
            if not self._can_pair(hello.uid):
                return
            self._uid = hello.uid
        elif hello.uid != self._uid:
            _LOGGER.warning(
                "Full-local mode serves one camera only, ignoring another one"
            )
            return
        if self._on_pair:
            on_pair, self._on_pair = self._on_pair, None
            on_pair(hello.uid)
        self._set_camera_issue(False)
        self._check_crash(hello.raw.get("poweron_reason"))
        self._cancel_fallback()
        self._start_session(hello.wakeup_type)
        self._is_quiet = not self._control.streams and not self._is_visit
        self._quiet_wakes.clear()
        self._control.streams = True
        self._cancel_change_timer()
        self._first_keyframe = None
        self._has_upload = False
        self._event_time = None
        if self._is_visit:
            self._picture_only = False
            kind = RING if hello.wakeup_type.upper() == "RING" else MOTION
            self._event_time = dt_util.utcnow()
            self._pictures.visit(kind, self._event_time)
        else:
            self._pictures.leave_event()
            if self._picture_only and not self._pictures.is_wanted:
                self._finish_unwatched()
        self._coordinator.async_local_hello(
            hello.uid,
            wakeup_type=hello.wakeup_type,
            firmware=hello.firmware,
            mac=hello.mac,
            raw=hello.raw,
        )
        self._registered.set()
        self._dismiss_wait_notice()
        pending, self.pending = self.pending, {}
        self._sending.update(pending)
        for key, value in pending.items():
            self._coordinator.async_create_task(
                self._async_send_pending(hello.uid, key, value)
            )
        if not pending:
            self._end_quiet_session()

    @callback
    def _check_crash(self, reason: Any) -> None:
        """Report a crash until the camera has started without one a few times."""
        if reason == CRASH_REASON:
            _LOGGER.warning("The camera restarted after a crash")
            self._clean_starts = 0
            async_set_issue(self._hass, self._owner, "camera_crashed", True)
        elif reason is not None:
            self._clean_starts += 1
            if self._clean_starts == CLEAN_STARTS:
                async_set_issue(self._hass, self._owner, "camera_crashed", False)

    @callback
    def restore_settings(self) -> None:
        """Tell the camera its last known settings when it registers."""
        if self._uid:
            self._keep_settings(self._uid)

    @callback
    def _on_properties(self, uid: str, props: dict) -> None:
        if uid == self._uid:
            self._coordinator.async_local_properties(uid, props)
            self._keep_settings(uid)

    @callback
    def _on_disconnect(self, uid: str) -> None:
        if uid == self._uid:
            self._in_session = self._is_quiet = False
            if self._awaits_upload and not self._video_failed:
                self._unsub_fallback = async_call_later(
                    self._hass, UPLOAD_AFTER_DISCONNECT, self._on_no_upload
                )
            else:
                self._pictures.leave_event()
            if not self._is_visit:
                self._picture_only = False
            self._coordinator.async_local_disconnect(uid)
