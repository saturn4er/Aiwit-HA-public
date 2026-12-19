"""Data coordinator for Aiwit — bridges threaded client → HA event loop."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Coroutine
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from functools import partial
from typing import TYPE_CHECKING, Any, Callable, Optional

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import CALLBACK_TYPE, HassJob, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from .client import AiwitClient, decode_battery_level
from .const import (
    DEFAULT_MODEL,
    DOMAIN,
    EVENT_AIWIT,
    EVENT_THUMBNAIL,
    FORMAT_PING_INTERVAL,
    FORMAT_TIMEOUT,
    LOWEST_REPORTED_LEVEL,
    MANUFACTURER,
    MOTION_OFF_DELAY,
    RING_OFF_DELAY,
    RING_VOLUME_TIMEOUT,
    STATUS_RETRY_DELAYS,
    THUMBNAIL_FETCH_DELAY,
    THUMBNAIL_RETRIES,
    THUMBNAIL_RETRY_DELAY,
    device_name,
)
from .pairing import async_camera_found, async_check_account, async_may_serve
from .picture_store import PictureStore

if TYPE_CHECKING:
    from .local.manager import LocalServer

_LOGGER = logging.getLogger(__name__)

# "state" of a camera that somebody watches, as the cloud reports it.
STATE_STREAMING = 1


def normalize_local_properties(data: dict[str, Any]) -> dict[str, Any]:
    """Translate properties sent by the camera to the names the cloud uses.

    Accepts ``{category: value}`` as well as a raw message holding a ``properties``
    list of ``{"category": ..., "value": ...}``.
    """
    props = dict(data)
    nested = props.pop("properties", None)
    if isinstance(nested, dict):
        props.update(nested)
    elif isinstance(nested, list):
        for item in nested:
            if isinstance(item, dict) and isinstance(item.get("category"), str):
                props[item["category"]] = item.get("value")

    def _take_int(key: str) -> int | None:
        try:
            return int(props.pop(key))
        except (KeyError, TypeError, ValueError, OverflowError):
            return None

    rssi = _take_int("rssi")
    wifi = _take_int("wifi")
    if rssi is None:
        rssi = wifi
    if rssi is not None and rssi < 0:
        props["rssi"] = rssi

    battery = _take_int("battery_level")
    if battery is not None and battery >= 0:
        props["battery_percent"], props["battery_charging"] = decode_battery_level(
            battery
        )

    pir = _take_int("PIR")
    if pir is not None:
        props["PIR"] = pir
    return props


def _storage_size(data: dict[str, Any]) -> tuple[int, int] | None:
    """Return the size and the free space of the SD card in MiB, None if not reported.

    The camera reports -1 while it has not read the card.
    """
    for keys in (("sd_size", "sd_free_size"), ("tf_volume", "tf_free_space")):
        try:
            size, free = (int(data[key]) for key in keys)
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
        if size >= 0 and free >= 0:
            return size, free
    return None


@dataclass
class DeviceData:
    udid: str
    ring: bool = False
    motion: bool = False
    battery: Optional[int] = None
    charging: Optional[bool] = None
    rssi: Optional[int] = None
    online: bool = False
    # Full-local: whether the camera, asleep or awake, is in reach; None until it is known.
    reachable: Optional[bool] = None
    ssid: Optional[str] = None
    firmware: Optional[str] = None
    mcu_ver: Optional[str] = None
    model: Optional[str] = None
    # Motion detection: 0 is off, 1 (fast) to 25 (slow) is on.
    pir_level: Optional[int] = None
    # The level in the last report of the camera, which rounds the lowest ones up.
    pir_reported: Optional[int] = None
    # The level that applies while the detection is on.
    motion_delay: Optional[int] = None
    # SD card, in MiB.
    sd_size: Optional[int] = None
    sd_free: Optional[int] = None
    nn_sens: Optional[int] = None
    nn_label: Optional[bool] = None  # human detection
    image_path: Optional[str] = None
    image_clip: Optional[str] = None
    ring_volume: Optional[int] = None
    led_mode: Optional[int] = None
    mac: Optional[str] = None
    last_ring: Optional[datetime] = None
    last_motion: Optional[datetime] = None
    image_bytes: Optional[bytes] = None
    image_updated: Optional[datetime] = None
    # The event that the picture belongs to; full-local also tells when it was taken.
    image_event: Optional[str] = None
    image_event_time: Optional[datetime] = None
    image_taken: Optional[datetime] = None


@dataclass
class AiwitData:
    """What a loaded entry runs; an entry without an account has no client."""

    client: AiwitClient | None
    coordinator: AiwitCoordinator
    platforms: list[Platform]
    local: LocalServer | None = None


type AiwitConfigEntry = ConfigEntry[AiwitData]


# Properties that the camera confirms, with the name of their error messages.
CONFIRMED_PROPERTIES = {"ring_volume": "ring_volume", "PIR": "motion_sensitivity"}


def _property_error(key: str, error: str) -> HomeAssistantError:
    return HomeAssistantError(
        translation_domain=DOMAIN,
        translation_key=f"{CONFIRMED_PROPERTIES[key]}_{error}",
    )


def _format_error(error: str) -> HomeAssistantError:
    return HomeAssistantError(
        translation_domain=DOMAIN, translation_key=f"sd_format_{error}"
    )


# The error number of a camera that is busy with a live view or a playback.
_CAMERA_BUSY = -3


class AiwitCoordinator(DataUpdateCoordinator[dict[str, DeviceData]]):
    """Holds latest state per device; updated from socket callbacks.

    ``client`` is None when the entry has no access to the vendor cloud.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        client: AiwitClient | None,
        thumbnail_path: str | None = None,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=None,  # push-driven
        )
        self.client = client
        self._pictures = PictureStore(hass, thumbnail_path)
        self.devices: dict[str, DeviceData] = {}
        self._ring_unsub: dict[str, Any] = {}
        self._motion_unsub: dict[str, Any] = {}
        self._refresh_scheduled = False
        self._refresh_timer: asyncio.TimerHandle | None = None
        self._stopped = False
        self._tasks: set[asyncio.Task] = set()
        self._last_archive_event: dict[tuple[str, str], datetime] = {}
        self._announced_thumbs: set[tuple[str, str, str]] = set()
        self.local_udid: str | None = None
        self._served_locally = False
        self._property_requests: dict[
            tuple[str, str], tuple[int, asyncio.Future[bool]]
        ] = {}
        self._format_requests: dict[str, asyncio.Future[None]] = {}
        # Empty once the camera has reported.
        self._status_retries: dict[str, list[CALLBACK_TYPE]] = {}
        self._streaming: set[str] = set()
        # The human detection that was sent and that the camera has not reported yet.
        self._sent_detection: dict[str, tuple[bool | None, int | None]] = {}
        self._relay_listeners: dict[str, Callable[[dict], None]] = {}
        self._event_listeners: dict[tuple[str, str], Callable[[], None]] = {}
        # The details of each camera that the device registry has.
        self._registered: dict[str, tuple] = {}

        if client is None:
            return
        client.on_ring = self._from_client(self._on_ring)
        client.on_pir = self._from_client(self._on_pir)
        client.on_device_info = self._from_client(self._on_cloud_device_info)
        client.on_device_properties = self._from_client(
            self._on_cloud_device_properties
        )
        client.on_state = self._from_client(self._on_state)
        client.on_property_set = self._from_client(self._on_cloud_property_set)
        client.on_card_formatted = self._from_client(self._on_cloud_card_formatted)
        client.on_relay = self._from_client(self._on_relay)
        client.on_account_devices = partial(
            hass.loop.call_soon_threadsafe, self._on_account_devices
        )
        client.on_login_refused = partial(
            hass.loop.call_soon_threadsafe, self._on_login_refused
        )
        client.on_connected = partial(
            hass.loop.call_soon_threadsafe, self._on_connected
        )
        client.on_disconnected = partial(
            hass.loop.call_soon_threadsafe, self._on_disconnected
        )

    def _from_client(
        self, handler: Callable[[str, dict], None]
    ) -> Callable[[str, dict], None]:
        """Wrap a handler for the client thread.

        It runs in the event loop, and only for the cameras that this entry may serve.
        """

        @callback
        def _run(udid: str, payload: dict) -> None:
            if self._may_serve(udid):
                handler(udid, payload)

        return partial(self.hass.loop.call_soon_threadsafe, _run)

    @callback
    def _may_serve(self, udid: str) -> bool:
        return udid in self.devices or async_may_serve(
            self.hass, self.config_entry, udid
        )

    @callback
    def async_listen_relay(
        self, udid: str, listener: Callable[[dict], None]
    ) -> Callable[[], None]:
        """Call listener with the relay session that the cloud opens for the camera."""
        self._relay_listeners[udid] = listener

        @callback
        def _remove() -> None:
            self._relay_listeners.pop(udid, None)

        return _remove

    @callback
    def async_listen_events(
        self, udid: str, kind: str, listener: Callable[[], None]
    ) -> Callable[[], None]:
        """Call listener for every event of a kind, also for one that came before it."""
        self._event_listeners[udid, kind] = listener
        if (udid, kind) in self._last_archive_event:
            listener()

        @callback
        def _remove() -> None:
            self._event_listeners.pop((udid, kind), None)

        return _remove

    def _on_relay(self, udid: str, session: dict) -> None:
        if listener := self._relay_listeners.get(udid):
            listener(session)

    def _on_cloud_property_set(self, udid: str, result: dict) -> None:
        if not self._is_served_locally(udid):
            self.async_property_set(udid, result["values"], result["ok"])

    @callback
    def async_property_set(self, udid: str, values: dict[str, Any], ok: bool) -> None:
        """The camera answered a change of its properties, or the cloud refused it."""
        if ok:
            self._camera_reported(udid)
        for key in CONFIRMED_PROPERTIES:
            value = values.get(key)
            if ok and value is not None:
                self._on_device_properties(udid, {key: value})
            wanted, request = self._property_requests.get((udid, key), (None, None))
            if request is None or request.done():
                continue
            if not ok:
                if value in (None, wanted):
                    request.set_exception(_property_error(key, "refused"))
            elif value == wanted:
                request.set_result(True)

    async def async_change_ring_volume(
        self, udid: str, value: int, send: Callable[[], Awaitable[None]]
    ) -> bool:
        """Send a new volume and wait until the camera confirms it."""
        return await self.async_change_property(udid, "ring_volume", value, send)

    async def async_change_property(
        self, udid: str, key: str, value: int, send: Callable[[], Awaitable[None]]
    ) -> bool:
        """Send a new value of a property and wait until the camera confirms it.

        Returns False as soon as a newer change replaces this one.
        """
        _, previous = self._property_requests.get((udid, key), (None, None))
        if previous and not previous.done():
            previous.set_result(False)
        request = self.hass.loop.create_future()
        self._property_requests[udid, key] = (value, request)
        try:
            await send()
            async with asyncio.timeout(RING_VOLUME_TIMEOUT):
                return await request
        except TimeoutError as err:
            raise _property_error(key, "unconfirmed") from err
        except ConnectionError as err:
            if request.done() and not request.exception():
                return request.result()
            raise _property_error(key, "offline") from err
        finally:
            if self._property_requests.get((udid, key)) == (value, request):
                del self._property_requests[udid, key]

    def _on_cloud_card_formatted(self, udid: str, answer: dict) -> None:
        if not self._is_served_locally(udid):
            self.async_card_formatted(udid, answer)

    @callback
    def is_formatting(self, udid: str) -> bool:
        return udid in self._format_requests

    @callback
    def async_card_formatted(self, udid: str, answer: dict[str, Any]) -> None:
        """The camera answered the request to format its SD card, or the cloud refused it."""
        error_numbers = answer.get("err_no", 0), answer.get("ret", 0)
        info = answer.get("info")
        size = _storage_size(info) if isinstance(info, dict) else None
        error = None
        if any(error_numbers):
            _LOGGER.warning("The SD card was not formatted (err_no %s, ret %s)", *error_numbers)
            error = "busy" if _CAMERA_BUSY in error_numbers else "failed"
        elif size is None:
            error = "failed"
        else:
            self._on_device_info(udid, info)
            if size[0] == 0:
                error = "no_card"
        request = self._format_requests.get(udid)
        if request is None or request.done():
            return
        if error:
            request.set_exception(_format_error(error))
        else:
            request.set_result(None)

    async def async_format_card(
        self, udid: str | None, send: Callable[[], Awaitable[None]]
    ) -> None:
        """Erase the SD card and wait until the camera confirms it.

        ``send`` returns once the request is on its way, or raises ConnectionError.
        """
        if udid is None:
            raise _format_error("offline")
        if udid in self._format_requests:
            raise _format_error("running")
        request = self.hass.loop.create_future()
        self._format_requests[udid] = request
        try:
            await send()
            _LOGGER.warning("Sent the camera %s the request to erase its SD card", udid[-8:])
            async with asyncio.timeout(FORMAT_TIMEOUT):
                await request
        except TimeoutError as err:
            raise _format_error("unconfirmed") from err
        except ConnectionError as err:
            raise _format_error("offline") from err
        finally:
            del self._format_requests[udid]

    async def async_format_card_through_cloud(self, udid: str) -> None:
        """Erase the SD card through the cloud, and keep the camera awake meanwhile."""

        async def _keep_awake() -> None:
            while True:
                await asyncio.sleep(FORMAT_PING_INTERVAL)
                await self.hass.async_add_executor_job(self.client.ping_device, udid)

        send = partial(self.hass.async_add_executor_job, self.client.format_card, udid)
        pings = self.async_create_task(_keep_awake())
        try:
            await self.async_format_card(udid, send)
        finally:
            pings.cancel()

    @callback
    def _expect_report(self, udid: str) -> None:
        """Wake a camera a few more times if the status wake of the start stays unanswered."""
        if self._stopped or udid in self._status_retries:
            return
        job = HassJob(partial(self._retry_status_wake, udid), cancel_on_shutdown=True)
        self._status_retries[udid] = [
            async_call_later(self.hass, delay, job) for delay in STATUS_RETRY_DELAYS
        ]

    @callback
    def _retry_status_wake(self, udid: str, _now: datetime) -> None:
        busy = (
            udid in self.client.live_devices
            or udid in self._streaming
            or self.is_formatting(udid)
        )
        if not busy and not self._is_served_locally(udid):
            self.hass.async_add_executor_job(self.client.wakeup_device, udid)

    @callback
    def _camera_reported(self, udid: str) -> None:
        for cancel in self._status_retries.get(udid, []):
            cancel()
        self._status_retries[udid] = []

    def _ensure_device(self, udid: str) -> DeviceData:
        if udid not in self.devices:
            self.devices[udid] = DeviceData(udid=udid)
            self.async_create_task(self._async_restore_picture(udid))
            self._schedule_push()
        return self.devices[udid]

    @callback
    def async_set_local_udid(self, udid: str) -> None:
        """Declare the camera of the full-local mode, connected or not."""
        self.local_udid = udid
        self._ensure_device(udid)

    @callback
    def async_local_hello(
        self,
        udid: str,
        *,
        wakeup_type: str | None,
        firmware: str | None,
        mac: str | None,
        raw: dict[str, Any],
    ) -> None:
        """The camera woke up and registered on the local control server."""
        self.async_set_local_udid(udid)
        self._served_locally = True
        dev = self.devices[udid]
        dev.online = dev.reachable = True
        # The registration holds a short form (355) of the reported version (3.5.5).
        if firmware and (dev.firmware or "").replace(".", "") != firmware.replace(".", ""):
            is_short = len(firmware) == 3 and firmware.isdigit()
            dev.firmware = ".".join(firmware) if is_short else firmware
        if isinstance(category := raw.get("category"), str):
            dev.model = category
        dev.mac = mac or dev.mac
        self._schedule_push()
        kind = (wakeup_type or "").upper()
        if kind == "RING":
            self._on_ring(udid, raw)
        elif kind == "PIR":
            self._on_pir(udid, raw)
        self.async_local_properties(udid, raw)

    @callback
    def async_local_properties(self, udid: str, data: dict[str, Any]) -> None:
        """The camera reported properties or telemetry to the local server."""
        props = normalize_local_properties(data)
        if "battery_percent" in props:
            self._on_device_info(udid, props)
        self._on_device_properties(udid, props)

    @callback
    def async_local_disconnect(self, udid: str) -> None:
        """The camera closed its local connection, usually to go back to sleep."""
        self._ensure_device(udid).online = False
        self._schedule_push()

    @callback
    def async_set_reachable(self, udid: str, reachable: bool) -> None:
        """The local server hears the camera, or has lost it."""
        dev = self._ensure_device(udid)
        if dev.reachable is not reachable:
            dev.reachable = reachable
            self._schedule_push()

    @callback
    def async_restore(self, udid: str, field: str, value: Any) -> None:
        """Keep the value from before a restart until the camera reports a new one."""
        dev = self._ensure_device(udid)
        if value is not None and getattr(dev, field) is None:
            setattr(dev, field, value)
            self._schedule_push()

    def _is_served_locally(self, udid: str) -> bool:
        """The local server is the only source of state for the camera it serves."""
        return self._served_locally and udid == self.local_udid

    def _schedule_push(self) -> None:
        """Update the entities shortly: a camera can send several messages a second."""
        if self._refresh_scheduled:
            return
        self._refresh_scheduled = True

        def _do_refresh() -> None:
            self._refresh_scheduled = False
            for dev in self.devices.values():
                self._update_device(dev)
            self.async_set_updated_data(dict(self.devices))

        def _arm() -> None:
            if not self._stopped:
                self._refresh_timer = self.hass.loop.call_later(0.5, _do_refresh)

        self.hass.loop.call_soon_threadsafe(_arm)

    @callback
    def _update_device(self, dev: DeviceData) -> None:
        """Keep the details of the camera in the device registry."""
        serial = self.client.serial_number(dev.udid) if self.client else None
        details = (dev.model, dev.firmware, dev.mac, serial)
        if not self.config_entry or self._registered.get(dev.udid) == details:
            return
        self._registered[dev.udid] = details
        registry = dr.async_get(self.hass)
        identifiers = {(DOMAIN, dev.udid)}
        entry_id = self.config_entry.entry_id
        known = next(
            (
                device
                for device in dr.async_entries_for_config_entry(registry, entry_id)
                if identifiers <= device.identifiers
            ),
            None,
        )
        info: dict[str, Any] = {"model": dev.model or (known and known.model) or DEFAULT_MODEL}
        if dev.firmware:
            info["sw_version"] = dev.firmware
        device = registry.async_get_or_create(
            config_entry_id=entry_id,
            identifiers=identifiers,
            name=device_name(dev.udid),
            manufacturer=MANUFACTURER,
            serial_number=serial or (known and known.serial_number) or dev.udid,
            **info,
        )
        if dev.mac and re.fullmatch(r"[0-9A-Fa-f]{12}", re.sub(r"[:-]", "", dev.mac)):
            connections = {(dr.CONNECTION_NETWORK_MAC, dr.format_mac(dev.mac))}
            try:
                registry.async_update_device(
                    device.id, new_connections=device.connections | connections
                )
            except HomeAssistantError:
                _LOGGER.debug("Another device already has the address of the camera")

    def _on_ring(self, udid: str, raw: dict) -> None:
        self._camera_reported(udid)
        dev = self._ensure_device(udid)
        dev.ring = True
        dev.last_ring = datetime.now(timezone.utc)
        self._schedule_push()
        self._schedule_auto_off(udid, "ring")
        event_time = datetime.now(timezone.utc)
        if self._fire_aiwit_event(udid, "ring", event_time):
            self._schedule_thumbnail_fetch(udid, event_time, "ring")

    def _on_pir(self, udid: str, raw: dict) -> None:
        self._camera_reported(udid)
        dev = self._ensure_device(udid)
        dev.motion = True
        dev.last_motion = datetime.now(timezone.utc)
        self._schedule_push()
        self._schedule_auto_off(udid, "motion")
        event_time = datetime.now(timezone.utc)
        if self._fire_aiwit_event(udid, "pir", event_time):
            self._schedule_thumbnail_fetch(udid, event_time, "pir")

    def _fire_aiwit_event(
        self, udid: str, event_type: str, event_time: Optional[datetime] = None
    ) -> bool:
        """Publish one HA event per physical socket notification."""
        now = event_time or datetime.now(timezone.utc)
        key = (udid, event_type)
        previous = self._last_archive_event.get(key)
        if previous and (now - previous).total_seconds() < 5:
            return False
        self._last_archive_event[key] = now
        if listener := self._event_listeners.get(key):
            listener()
        self.hass.loop.call_soon_threadsafe(
            self.hass.bus.async_fire,
            EVENT_AIWIT,
            {
                "device_udid": udid,
                "event_type": event_type,
                "timestamp": now.isoformat(),
            },
        )
        return True

    def _on_cloud_device_info(self, udid: str, info: dict) -> None:
        if not self._is_served_locally(udid):
            self._camera_reported(udid)
            self._on_device_info(udid, info)

    def _on_cloud_device_properties(self, udid: str, props: dict) -> None:
        if not self._is_served_locally(udid):
            self._camera_reported(udid)
            self._on_device_properties(udid, props)

    def _take_motion_level(self, dev: DeviceData, value: Any) -> bool:
        """Keep a motion level; return whether it is a new one.

        A value that is set has the level in the high byte. A report has the bare level,
        and its lowest one also stands for the levels below.
        """
        try:
            value = int(value)
        except (TypeError, ValueError, OverflowError):
            return False
        before = dev.pir_level, dev.pir_reported, dev.motion_delay
        if value > 0xFF:
            dev.pir_level = value >> 8
        else:
            dev.pir_reported = value
            lowest = 0 if self._is_served_locally(dev.udid) else 1
            if value != LOWEST_REPORTED_LEVEL:
                dev.pir_level = value
            elif dev.pir_level is None or not lowest <= dev.pir_level <= value:
                dev.pir_level = 1
        dev.motion_delay = dev.pir_level or dev.motion_delay
        return before != (dev.pir_level, dev.pir_reported, dev.motion_delay)

    @staticmethod
    def _take_storage(dev: DeviceData, data: dict) -> bool:
        """Keep the state of the SD card; return whether it has changed."""
        found = _storage_size(data)
        if found is None or found == (dev.sd_size, dev.sd_free):
            return False
        dev.sd_size, dev.sd_free = found
        return True

    def _on_device_info(self, udid: str, info: dict) -> None:
        dev = self._ensure_device(udid)
        changed = self._take_storage(dev, info)
        if info.get("battery_percent") is not None and dev.battery != info["battery_percent"]:
            dev.battery = info["battery_percent"]
            changed = True
        if "battery_charging" in info and dev.charging != info["battery_charging"]:
            dev.charging = info["battery_charging"]
            changed = True
        if "rssi" in info and dev.rssi != info["rssi"]:
            dev.rssi = info["rssi"]
            changed = True
        if changed:
            self._schedule_push()

    def _on_device_properties(self, udid: str, props: dict) -> None:
        dev = self._ensure_device(udid)
        changed = self._take_storage(dev, props)
        if "nn_sens" in props or "nn_label" in props:
            self._sent_detection.pop(udid, None)
        if "rssi" in props and dev.rssi != props["rssi"]:
            dev.rssi = props["rssi"]
            changed = True
        if "ssid" in props and dev.ssid != props["ssid"]:
            dev.ssid = props["ssid"]
            changed = True
        if "firmware_ver" in props and dev.firmware != props["firmware_ver"]:
            dev.firmware = props["firmware_ver"]
            changed = True
        if "mcu_ver" in props and dev.mcu_ver != props["mcu_ver"]:
            dev.mcu_ver = props["mcu_ver"]
            changed = True
        if "PIR" in props:
            changed |= self._take_motion_level(dev, props["PIR"])
        if "nn_sens" in props:
            try:
                nn_sens = int(props["nn_sens"])
                if dev.nn_sens != nn_sens:
                    dev.nn_sens = nn_sens
                    changed = True
            except (TypeError, ValueError, OverflowError):
                pass
        if "nn_label" in props:
            try:
                nn_label = bool(int(props["nn_label"]))
                if dev.nn_label != nn_label:
                    dev.nn_label = nn_label
                    changed = True
            except (TypeError, ValueError, OverflowError):
                pass
        if "ring_volume" in props:
            try:
                ring_volume = int(props["ring_volume"])
                if dev.ring_volume != ring_volume:
                    dev.ring_volume = ring_volume
                    changed = True
            except (TypeError, ValueError, OverflowError):
                pass
        if "led_mode" in props:
            try:
                led_mode = int(props["led_mode"])
                if dev.led_mode != led_mode:
                    dev.led_mode = led_mode
                    changed = True
            except (TypeError, ValueError, OverflowError):
                pass
        if "mac" in props and dev.mac != props["mac"]:
            dev.mac = props["mac"]
            changed = True
        if changed:
            self._schedule_push()

    def refresh_device(self, udid: str) -> None:
        """Wake device + request state (Refresh button)."""
        self.client.wakeup_device(udid)
        self.client.request_devices_state()

    async def async_write_properties(self, udid: str, props: dict[str, int]) -> None:
        """Change properties through the cloud; the camera reports them once it wakes up."""
        try:
            await self.hass.async_add_executor_job(
                self.client.update_properties_rest, udid, props
            )
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("The cloud refused a change: %s", type(err).__name__)
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="cloud_write_failed"
            ) from err
        await self.hass.async_add_executor_job(self.client.wakeup_device, udid)

    async def async_set_human_detection(
        self, udid: str, *, enabled: bool | None = None, level: int | None = None
    ) -> None:
        """Change the human detection or its accuracy; the cloud wants both at once.

        The cloud ignores the change of a secondary account without an error, so the
        entities show the value that the camera reports.
        """
        dev = self._ensure_device(udid)
        known = self._sent_detection.get(udid, (dev.nn_label, dev.nn_sens))
        enabled = known[0] if enabled is None else enabled
        level = known[1] if level is None else level
        props = {}
        if level is not None:
            props["nn_sens"] = level
        if enabled is not None:
            props["nn_label"] = int(enabled)
        self._sent_detection[udid] = enabled, level
        try:
            await self.async_write_properties(udid, props)
        except HomeAssistantError:
            self._sent_detection.pop(udid, None)
            raise

    def _on_state(self, udid: str, state: dict) -> None:
        if self._is_served_locally(udid):
            return
        async_camera_found(self.hass, self.config_entry, udid)
        self._expect_report(udid)
        if state.get("state") == STATE_STREAMING:
            self._streaming.add(udid)
        elif "state" in state:
            self._streaming.discard(udid)
        dev = self._ensure_device(udid)
        was_online = dev.online
        if "state" in state:
            dev.online = True
        if dev.online != was_online:
            self._schedule_push()

    def _on_connected(self) -> None:
        for udid in self.client.known_devices:
            if self._may_serve(udid) and not self._is_served_locally(udid):
                self._ensure_device(udid).online = True
        self._schedule_push()

    @callback
    def _on_account_devices(self, udids: list[str]) -> None:
        """Show the serial numbers, and name the cameras that the account does not have."""
        self._schedule_push()
        if self.config_entry:
            async_check_account(self.hass, self.config_entry, udids)

    @callback
    def _on_login_refused(self) -> None:
        """Ask the user for the password of the account."""
        if self.config_entry and not self._stopped:
            self.config_entry.async_start_reauth(self.hass)

    def _on_disconnected(self) -> None:
        self._streaming.clear()
        for dev in self.devices.values():
            if not self._is_served_locally(dev.udid):
                dev.online = False
        self._schedule_push()

    def _schedule_auto_off(self, udid: str, kind: str) -> None:
        """Turn ring/motion back to OFF after EVENT_OFF_DELAY seconds."""

        def _off() -> None:
            dev = self.devices.get(udid)
            if not dev:
                return
            if kind == "ring":
                dev.ring = False
            else:
                dev.motion = False
            self.async_set_updated_data(dict(self.devices))

        key = f"{udid}:{kind}"
        handle = self._ring_unsub if kind == "ring" else self._motion_unsub

        def schedule() -> None:
            if self._stopped:
                return
            old = handle.get(key)
            if old:
                old.cancel()
            delay = RING_OFF_DELAY if kind == "ring" else MOTION_OFF_DELAY
            handle[key] = self.hass.loop.call_later(delay, _off)

        self.hass.loop.call_soon_threadsafe(schedule)

    def _schedule_thumbnail_fetch(
        self, udid: str, event_time: datetime, event_type: str = "unknown"
    ) -> None:
        """Fetch the thumbnail of an event from the cloud and announce it.

        The camera of the full-local mode records nothing in the cloud.
        """
        if udid == self.local_udid:
            return

        async def _delayed() -> None:
            await asyncio.sleep(THUMBNAIL_FETCH_DELAY)
            for attempt in range(THUMBNAIL_RETRIES):
                try:
                    res = await self.hass.async_add_executor_job(
                        self.client.fetch_event_thumbnail_ex, udid, event_time
                    )
                except Exception as err:  # noqa: BLE001
                    _LOGGER.debug("Cannot fetch a thumbnail: %s", type(err).__name__)
                    res = None
                if res:
                    img, clip_name = res
                    dev = self._ensure_device(udid)
                    dev.image_bytes = img
                    dev.image_updated = datetime.now(timezone.utc)
                    dev.image_clip = clip_name
                    dev.image_event = event_type
                    dev.image_event_time = event_time
                    dev.image_taken = None
                    path = url = None
                    try:
                        path, url = await self._pictures.async_save_thumbnail(
                            udid, clip_name, img
                        )
                        dev.image_path = path
                    except OSError as err:
                        _LOGGER.warning("Cannot write the picture of an event: %s", err)
                    self._schedule_push()
                    announce_key = (udid, clip_name, event_type)
                    if announce_key in self._announced_thumbs:
                        return
                    self._announced_thumbs.add(announce_key)
                    if len(self._announced_thumbs) > 200:
                        self._announced_thumbs.clear()
                    self.hass.bus.async_fire(
                        EVENT_THUMBNAIL,
                        {
                            "device_udid": udid,
                            "event_type": event_type,
                            "timestamp": event_time.isoformat(),
                            "clip_name": clip_name,
                            "image_path": path,
                            "image_url": url,
                        },
                    )
                    return

                if attempt + 1 < THUMBNAIL_RETRIES:
                    await asyncio.sleep(THUMBNAIL_RETRY_DELAY)

            _LOGGER.warning(
                "The cloud has no thumbnail for an event (%s) after %d attempts",
                event_type,
                THUMBNAIL_RETRIES,
            )

        def _arm() -> None:
            if not self._stopped:
                self.async_create_task(_delayed())

        self.hass.loop.call_soon_threadsafe(_arm)

    async def _async_restore_picture(self, udid: str) -> None:
        """Show the picture that the camera had before a restart."""
        stored = await self._pictures.async_load_latest(udid)
        dev = self.devices.get(udid)
        if stored is None or dev is None or dev.image_bytes:
            return
        dev.image_bytes = stored.jpeg
        dev.image_updated = stored.when
        if stored.kind:
            dev.image_event = stored.kind
            dev.image_event_time = stored.when
        self._schedule_push()

    async def async_event_picture(
        self, udid: str, kind: str, event_time: datetime, jpeg: bytes
    ) -> None:
        """Publish the picture of a ring or motion that the camera sent to us.

        A second picture of the same event replaces the first one without another
        `aiwit_thumbnail_ready`. The picture of an older event is ignored.
        """
        dev = self._ensure_device(udid)
        if dev.image_event_time and event_time < dev.image_event_time:
            return
        replaces = event_time == dev.image_event_time
        dev.image_bytes = jpeg
        dev.image_event_time = event_time
        # Dashboards load a picture again only when the state of its entity changes.
        dev.image_updated = event_time + timedelta(milliseconds=replaces)
        dev.image_event = kind
        dev.image_taken = datetime.now(timezone.utc)
        self._schedule_push()
        path = url = None
        try:
            path, url = await self._pictures.async_save_event(
                udid, kind, event_time, jpeg
            )
            dev.image_path = path
        except OSError as err:
            _LOGGER.warning("Cannot write the picture of an event: %s", err)
        if replaces:
            return
        self.hass.bus.async_fire(
            EVENT_THUMBNAIL,
            {
                "device_udid": udid,
                "event_type": kind,
                "timestamp": event_time.isoformat(),
                "clip_name": None,
                "image_path": path,
                "image_url": url,
            },
        )

    async def _async_fetch_thumbnail(self, udid: str) -> None:
        """Manual thumbnail request without an event timestamp."""
        img = await self.hass.async_add_executor_job(
            self.client.fetch_latest_thumbnail, udid
        )
        if img:
            dev = self._ensure_device(udid)
            dev.image_bytes = img
            dev.image_updated = datetime.now(timezone.utc)
            dev.image_event = dev.image_event_time = dev.image_taken = None
            self._schedule_push()
        else:
            _LOGGER.debug("The cloud has no thumbnail")

    async def async_request_thumbnail(self, udid: str) -> None:
        """Fetch the latest thumbnail on request."""
        await self._async_fetch_thumbnail(udid)

    async def async_start(self) -> None:
        """Start background client thread."""
        if self.client:
            await self.hass.async_add_executor_job(self.client.start_background)

    @callback
    def async_create_task(self, work: Coroutine[Any, Any, None]) -> asyncio.Task:
        """Run work that ends with the entry."""
        task = self.hass.async_create_task(work)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def async_run(self, work: Coroutine[Any, Any, None]) -> None:
        """Wait for work that is given up when the entry is unloaded."""
        task = self.async_create_task(work)
        try:
            await asyncio.wait({task})
        except asyncio.CancelledError:
            task.cancel()
            raise
        if task.cancelled():
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="entry_unloaded"
            )
        task.result()

    async def async_stop(self) -> None:
        self._stopped = True
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        for (_, key), (_, request) in self._property_requests.items():
            if not request.done():
                request.set_exception(_property_error(key, "offline"))
        for cancels in self._status_retries.values():
            for cancel in cancels:
                cancel()
        timers = [*self._ring_unsub.values(), *self._motion_unsub.values()]
        for timer in (self._refresh_timer, *timers):
            if timer:
                timer.cancel()
        if self.client:
            await self.hass.async_add_executor_job(self.client.stop)
        await asyncio.gather(*tasks, return_exceptions=True)

    async def _async_update_data(self) -> dict[str, DeviceData]:
        return dict(self.devices)
