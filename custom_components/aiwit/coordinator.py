"""Data coordinator for Aiwit — bridges threaded client → HA event loop."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Coroutine
import logging
import re
from pathlib import Path
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import partial
from typing import Any, Callable, Optional

from homeassistant.core import CALLBACK_TYPE, HassJob, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from .client import AiwitClient, decode_battery_level
from .const import (
    RING_VOLUME_TIMEOUT,
    DOMAIN,
    EVENT_AIWIT,
    EVENT_THUMBNAIL,
    THUMBNAIL_WWW_DIR,
    MOTION_OFF_DELAY,
    RING_OFF_DELAY,
    STATUS_RETRY_DELAYS,
    THUMBNAIL_FETCH_DELAY,
    THUMBNAIL_RETRIES,
    THUMBNAIL_RETRY_DELAY,
)
from .pairing import async_camera_found, async_check_account, async_may_serve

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
        # The camera holds the level in the high byte, the cloud reports it as is.
        props["PIR"] = pir >> 8 if pir > 0xFF else pir
    return props


@dataclass
class DeviceData:
    udid: str
    ring: bool = False
    motion: bool = False
    battery: Optional[int] = None
    charging: bool = False
    rssi: Optional[int] = None
    online: bool = False
    ssid: Optional[str] = None
    firmware: Optional[str] = None
    mcu_ver: Optional[str] = None
    pir_level: Optional[int] = None
    motion_enable: Optional[bool] = None
    nn_sens: Optional[int] = None
    nn_label: Optional[bool] = None  # detection humaine on/off
    image_path: Optional[str] = None
    image_clip: Optional[str] = None
    ring_volume: Optional[int] = None
    led_mode: Optional[int] = None
    mac: Optional[str] = None
    last_ring: Optional[datetime] = None
    last_motion: Optional[datetime] = None
    image_bytes: Optional[bytes] = None
    image_updated: Optional[datetime] = None
    extra: dict[str, Any] = field(default_factory=dict)


def _volume_error(key: str) -> HomeAssistantError:
    return HomeAssistantError(translation_domain=DOMAIN, translation_key=key)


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
        # Absolute dir for thumbnails, or None/empty = default <config>/www/aiwit
        self.thumbnail_path = (thumbnail_path or "").strip() or None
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
        self._volume_requests: dict[str, tuple[int, asyncio.Future[bool]]] = {}
        # Empty once the camera has reported.
        self._status_retries: dict[str, list[CALLBACK_TYPE]] = {}
        self._streaming: set[str] = set()
        self._relay_listeners: dict[str, Callable[[dict], None]] = {}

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
        client.on_relay = self._from_client(self._on_relay)
        client.on_account_devices = partial(
            hass.loop.call_soon_threadsafe, self._on_account_devices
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
        value = values.get("ring_volume")
        if ok and value is not None:
            self._on_device_properties(udid, {"ring_volume": value})
        wanted, request = self._volume_requests.get(udid, (None, None))
        if request is None or request.done():
            return
        if not ok:
            if value in (None, wanted):
                request.set_exception(_volume_error("ring_volume_refused"))
        elif value == wanted:
            request.set_result(True)

    async def async_change_ring_volume(
        self, udid: str, value: int, send: Callable[[], Awaitable[None]]
    ) -> bool:
        """Send a new volume and wait until the camera confirms it.

        Returns False as soon as a newer change replaces this one.
        """
        _, previous = self._volume_requests.get(udid, (None, None))
        if previous and not previous.done():
            previous.set_result(False)
        request = self.hass.loop.create_future()
        self._volume_requests[udid] = (value, request)
        try:
            await send()
            async with asyncio.timeout(RING_VOLUME_TIMEOUT):
                return await request
        except TimeoutError as err:
            raise _volume_error("ring_volume_unconfirmed") from err
        except ConnectionError as err:
            if request.done() and not request.exception():
                return request.result()
            raise _volume_error("ring_volume_offline") from err
        finally:
            if self._volume_requests.get(udid) == (value, request):
                del self._volume_requests[udid]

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
        watched = udid in self.client.live_devices or udid in self._streaming
        if not watched and not self._is_served_locally(udid):
            self.hass.async_add_executor_job(self.client.wakeup_device, udid)

    @callback
    def _camera_reported(self, udid: str) -> None:
        for cancel in self._status_retries.get(udid, []):
            cancel()
        self._status_retries[udid] = []

    def _ensure_device(self, udid: str) -> DeviceData:
        if udid not in self.devices:
            self.devices[udid] = DeviceData(udid=udid)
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
        dev.online = True
        # The registration holds a short form (355) of the reported version (3.5.5).
        dev.firmware = dev.firmware or firmware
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

    def _is_served_locally(self, udid: str) -> bool:
        """The local server is the only source of state for the camera it serves."""
        return self._served_locally and udid == self.local_udid

    def _schedule_push(self) -> None:
        """
        Planifie un rafraîchissement des entités, avec un debounce de 0.5s.

        IMPORTANT : sans ce debounce, un flot de messages `device-heartbeat`
        rapprochés (observés en rafale de plusieurs par seconde pendant le
        reverse engineering) déclenchait un `async_set_updated_data()` -- et
        donc une écriture d'état sur TOUTES les entités -- à chaque message,
        ce qui pouvait saturer le recorder et le websocket frontend et
        ralentir toute l'instance HA, pas seulement cette intégration.
        """
        if self._refresh_scheduled:
            return
        self._refresh_scheduled = True

        def _do_refresh() -> None:
            self._refresh_scheduled = False
            self.async_set_updated_data(dict(self.devices))

        def _arm() -> None:
            if not self._stopped:
                self._refresh_timer = self.hass.loop.call_later(0.5, _do_refresh)

        self.hass.loop.call_soon_threadsafe(_arm)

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

    def _on_device_info(self, udid: str, info: dict) -> None:
        dev = self._ensure_device(udid)
        changed = False
        if info.get("battery_percent") is not None and dev.battery != info["battery_percent"]:
            dev.battery = info["battery_percent"]
            changed = True
        charging = bool(info.get("battery_charging"))
        if dev.charging != charging:
            dev.charging = charging
            changed = True
        if "rssi" in info and dev.rssi != info["rssi"]:
            dev.rssi = info["rssi"]
            changed = True
        if changed:
            self._schedule_push()

    def _on_device_properties(self, udid: str, props: dict) -> None:
        dev = self._ensure_device(udid)
        changed = False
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
            try:
                pir_level = int(props["PIR"])
                if dev.pir_level != pir_level:
                    dev.pir_level = pir_level
                    changed = True
            except (TypeError, ValueError, OverflowError):
                pass
        if "motion_enable" in props:
            try:
                motion_enable = bool(int(props["motion_enable"]))
                if dev.motion_enable != motion_enable:
                    dev.motion_enable = motion_enable
                    changed = True
            except (TypeError, ValueError, OverflowError):
                pass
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

    def set_pir_level(self, udid: str, level: int) -> None:
        """Write PIR property via REST (plus fiable que la commande socket)."""
        try:
            self.client.update_properties_rest(udid, {"PIR": level})
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Aiwit: echec set_pir_level(%s): %s", udid, err)
        # Follow-up wakeup so the device eventually reports the new value
        self.client.wakeup_device(udid)

    def set_motion_enable(self, udid: str, enabled: bool) -> None:
        """Write motion_enable property via REST."""
        try:
            self.client.update_properties_rest(udid, {"motion_enable": int(enabled)})
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Aiwit: echec set_motion_enable(%s): %s", udid, err)
        self.client.wakeup_device(udid)

    def set_nn_sens(self, udid: str, level: int) -> None:
        """Write nn_sens (precision humanoide, curseur 15..50) via REST.

        L'app envoie nn_sens ET nn_label dans le meme appel : on fait pareil
        avec la derniere valeur connue de nn_label.
        """
        dev = self._ensure_device(udid)
        props: dict[str, Any] = {"nn_sens": level}
        if dev.nn_label is not None:
            props["nn_label"] = int(dev.nn_label)
        try:
            self.client.update_properties_rest(udid, props)
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Aiwit: echec set_nn_sens(%s): %s", udid, err)
            return
        dev.nn_sens = level  # optimiste : le device ne repousse la valeur qu'au prochain reveil
        self._schedule_push()
        self.client.wakeup_device(udid)

    def set_nn_label(self, udid: str, enabled: bool) -> None:
        """Write nn_label (detection humaine on/off) via REST."""
        dev = self._ensure_device(udid)
        props: dict[str, Any] = {"nn_label": int(enabled)}
        if dev.nn_sens is not None:
            props["nn_sens"] = dev.nn_sens
        try:
            self.client.update_properties_rest(udid, props)
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Aiwit: echec set_nn_label(%s): %s", udid, err)
            return
        dev.nn_label = enabled
        self._schedule_push()
        self.client.wakeup_device(udid)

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
        # "device-heartbeat" arrive très fréquemment (observé en rafale de
        # plusieurs par seconde) et ne fait quasiment jamais que confirmer
        # que le device est déjà en ligne -- on ne déclenche un
        # rafraîchissement que lors d'un vrai changement (offline->online),
        # sinon chaque heartbeat forcerait une écriture d'état HA inutile.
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
        """Tell the user which cameras of the entry the account does not have."""
        if self.config_entry:
            async_check_account(self.hass, self.config_entry, udids)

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

        # Tout (annulation de l'ancien timer + planification du nouveau) doit
        # s'exécuter sur la boucle asyncio de HA : on est appelé depuis le
        # thread réseau du client, et TimerHandle.cancel() n'est pas garanti
        # thread-safe si appelé depuis un autre thread.
        def schedule() -> None:
            if self._stopped:
                return
            old = handle.get(key)
            if old:
                old.cancel()
            delay = RING_OFF_DELAY if kind == "ring" else MOTION_OFF_DELAY
            handle[key] = self.hass.loop.call_later(delay, _off)

        self.hass.loop.call_soon_threadsafe(schedule)

    def _save_thumbnail_file(
        self, udid: str, clip_name: str, img: bytes
    ) -> tuple[str, str | None]:
        """Write the thumbnail to the configured directory (executor thread).

        Default: <config>/www/aiwit → image_url = /local/aiwit/...
        Custom absolute path (e.g. /media/.../thumbnails): image_url is None
        (use image_path with allowlist for notifications).

        Returns (absolute_path, image_url_or_None). Two files: a stable
        "last" file and one named after the clip.
        """
        if self.thumbnail_path:
            out_dir = Path(self.thumbnail_path)
        else:
            out_dir = Path(self.hass.config.path("www", THUMBNAIL_WWW_DIR))
        out_dir.mkdir(parents=True, exist_ok=True)
        short = re.sub(r"[^A-Za-z0-9_-]+", "_", udid[-12:])
        stem = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(clip_name).stem) or "clip"
        clip_file = out_dir / f"{short}_{stem}.jpg"
        last_file = out_dir / f"{short}_last.jpg"
        for target in (clip_file, last_file):
            tmp = target.with_suffix(".tmp")
            tmp.write_bytes(img)
            tmp.replace(target)  # atomique : pas de lecture d'un fichier a moitie ecrit
        abs_path = str(last_file)
        # /local/ URL only when writing under the HA www folder
        if self.thumbnail_path:
            url: str | None = None
        else:
            url = f"/local/{THUMBNAIL_WWW_DIR}/{last_file.name}"
        return abs_path, url

    def _schedule_thumbnail_fetch(
        self, udid: str, event_time: datetime, event_type: str = "unknown"
    ) -> None:
        """Fetch the thumbnail matching this event, retrying while cloud lags.

        Quand la vignette est prete : image entity mise a jour, fichier ecrit
        dans le repertoire configure (defaut www/aiwit) et evenement ``aiwit_thumbnail_ready`` publie. Les
        automations doivent declencher sur CET evenement (et non sur
        ``aiwit_event`` / le binary_sensor, qui arrivent ~10-60 s plus tot).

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
                    _LOGGER.debug("Aiwit: vignette erreur: %s", err)
                    res = None
                if res:
                    img, clip_name = res
                    dev = self._ensure_device(udid)
                    dev.image_bytes = img
                    dev.image_updated = datetime.now(timezone.utc)
                    dev.image_clip = clip_name
                    path = url = None
                    try:
                        path, url = await self.hass.async_add_executor_job(
                            self._save_thumbnail_file, udid, clip_name, img
                        )
                        dev.image_path = path
                    except Exception as err:  # noqa: BLE001
                        _LOGGER.warning("Aiwit: ecriture vignette impossible: %s", err)
                    self._schedule_push()
                    announce_key = (udid, clip_name, event_type)
                    if announce_key in self._announced_thumbs:
                        return  # meme clip deja annonce pour ce type d'event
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
                    _LOGGER.debug(
                        "Aiwit: vignette %s (event %s %s) prete, tentative %d/%d",
                        clip_name,
                        event_type,
                        event_time.isoformat(),
                        attempt + 1,
                        THUMBNAIL_RETRIES,
                    )
                    return

                if attempt + 1 < THUMBNAIL_RETRIES:
                    await asyncio.sleep(THUMBNAIL_RETRY_DELAY)

            _LOGGER.warning(
                "Aiwit: aucune vignette pour l'event %s/%s (%s) apres %d tentatives",
                udid,
                event_type,
                event_time.isoformat(),
                THUMBNAIL_RETRIES,
            )

        def _arm() -> None:
            if not self._stopped:
                self.async_create_task(_delayed())

        self.hass.loop.call_soon_threadsafe(_arm)

    async def _async_fetch_thumbnail(self, udid: str) -> None:
        """Manual thumbnail request without an event timestamp."""
        img = await self.hass.async_add_executor_job(
            self.client.fetch_latest_thumbnail, udid
        )
        if img:
            dev = self._ensure_device(udid)
            dev.image_bytes = img
            dev.image_updated = datetime.now(timezone.utc)
            self._schedule_push()
        else:
            _LOGGER.debug("Aiwit: pas de vignette recuperee pour %s", udid)

    async def async_request_thumbnail(self, udid: str) -> None:
        """Déclenchement manuel (ex: service ou bouton) sans timestamp d'event."""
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
            raise HomeAssistantError("The Aiwit entry was unloaded")
        task.result()

    async def async_stop(self) -> None:
        self._stopped = True
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        for _, request in self._volume_requests.values():
            if not request.done():
                request.set_exception(_volume_error("ring_volume_offline"))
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
