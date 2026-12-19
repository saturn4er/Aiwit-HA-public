"""Aiwit / EKEN cloud + realtime socket client (sync, for HA executor / threads)."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import socket
import threading
import time
from datetime import datetime, timedelta, timezone
import uuid
from email.utils import formatdate
from urllib.parse import quote_plus
from typing import Any, Callable, Optional

import requests

_LOGGER = logging.getLogger(__name__)

API_BASE = "https://api.v2.gdxp.com/"
APP_NAME = "aiwit"
APP_VERSION = "3.6.1"

# Every login ends the session of another client of the account.
RELOGIN_INTERVAL = 120.0
DEVICE_LIST_INTERVAL = 600.0
# How long a stop waits for a login that is on its way: its request ends after 15 s.
LOGIN_WAIT = 20.0


class ClientStopped(RuntimeError):
    """The client was stopped and may not contact the cloud."""

    def __init__(self) -> None:
        super().__init__("The Aiwit client is stopped")


class LoginRefused(RuntimeError):
    """The cloud does not accept the user name, the password or the client key."""


def _md5(s: str) -> str:
    return hashlib.md5(s.encode("utf-8")).hexdigest()


def decode_battery_level(raw: int) -> tuple[Optional[int], bool]:
    low = raw & 0xFF
    high = (raw >> 8) & 0xFF
    charging = high != 0
    if low == 255:
        return None, charging
    return min(low, 100), charging



def _ha_local_timezone():
    """Home Assistant configured timezone, fallback UTC."""
    try:
        from homeassistant.util import dt as dt_util

        return dt_util.DEFAULT_TIME_ZONE
    except Exception:  # noqa: BLE001
        return timezone.utc


class AiwitClient:
    """Sync client: REST login + persistent TCP message socket."""

    def __init__(
        self,
        username: str,
        password: str,
        udid: Optional[str] = None,
        *,
        login_sign_key: str = "",
        socket_key: str = "",
        session_id: Optional[str] = None,
        heartbeat_interval: float = 10.0,
        reconnect_delay: float = 5.0,
    ) -> None:
        self.username = username
        self.password = password
        self.udid = udid or str(uuid.uuid4())
        self.login_sign_key = login_sign_key
        self.socket_key = socket_key
        self.heartbeat_interval = heartbeat_interval
        self.reconnect_delay = reconnect_delay

        self.session_id = session_id
        self.msg_ip: Optional[str] = None
        self.msg_port: Optional[int] = None
        self.known_devices: list[str] = []
        # Cameras from REST, including shared ones; None until a request succeeded.
        self._listed_devices: Optional[dict[str, dict]] = None
        self._socket_devices: list[str] = []
        # Time of the next periodic request for the cameras.
        self._list_due_at = 0.0

        # Callbacks (set by coordinator)
        self.on_ring: Optional[Callable[[str, dict], None]] = None
        self.on_pir: Optional[Callable[[str, dict], None]] = None
        self.on_device_info: Optional[Callable[[str, dict], None]] = None
        self.on_device_properties: Optional[Callable[[str, dict], None]] = None
        self.on_state: Optional[Callable[[str, dict], None]] = None
        self.on_account_devices: Optional[Callable[[list[str]], None]] = None
        self.on_property_set: Optional[Callable[[str, dict], None]] = None
        self.on_card_formatted: Optional[Callable[[str, dict], None]] = None
        self.on_relay: Optional[Callable[[str, dict], None]] = None
        self.on_login_refused: Optional[Callable[[], None]] = None
        self.on_connected: Optional[Callable[[], None]] = None
        self.on_disconnected: Optional[Callable[[], None]] = None

        # Cameras with an open live view: a status request must not end their session.
        self.live_devices: set[str] = set()
        self._status_wakes: set[str] = set()
        self._last_property_target: Optional[str] = None
        self._last_format_target: Optional[str] = None
        # The change that follows once the cloud has stored it.
        self._stored_next: Optional[dict] = None

        self._sock: Optional[socket.socket] = None
        self._running = False
        self._kicked_out = False
        self._stopped = threading.Event()
        self._login_lock = threading.Lock()
        self._last_login_at: Optional[float] = None
        self._reported_kcp = False
        self._hb_counter = 0
        self._threads: list[threading.Thread] = []
        self._lock = threading.Lock()
        self._main_thread: Optional[threading.Thread] = None

    def _base_headers(self) -> dict[str, str]:
        return {
            "AppName": APP_NAME,
            "AppLang": "en",
            "AppVersion": APP_VERSION,
            "AppID": self.udid,
            "OS": "2",
            "User-Agent": "okhttp/4.9.0",
        }

    def _check_running(self) -> None:
        if self._stopped.is_set():
            raise ClientStopped

    def _renew_session(self, rejected: Optional[str]) -> None:
        """Replace a session that the cloud rejected, at most once per interval.

        Callers that were rejected with the same session share one login.
        """
        with self._login_lock:
            self._check_running()
            if self.session_id and self.session_id != rejected:
                return
            now = time.monotonic()
            if (
                self._last_login_at is not None
                and now - self._last_login_at < RELOGIN_INTERVAL
            ):
                raise RuntimeError("the last login was too recent")
            try:
                self.login()
            except requests.RequestException:
                raise
            except Exception:
                self._last_login_at = now
                raise
            self._last_login_at = now
            self._list_due_at = 0.0

    def login(self) -> dict:
        self._check_running()
        if not self.login_sign_key:
            raise RuntimeError(
                "Login signature key is missing (see tools/extract_keys.py)"
            )
        sign = _md5(f"{self.username}/{self.password}{self.login_sign_key}")
        # The server URL-decodes these two once more after decoding the form.
        data = {
            "username": quote_plus(self.username),
            "password": quote_plus(self.password),
            "pushToken": "pushToken",
            "sign": sign,
            "appSn": self.udid,
        }
        r = requests.post(
            API_BASE + "app_group/login",
            headers=self._base_headers(),
            data=data,
            timeout=15,
        )
        r.raise_for_status()
        payload = r.json()
        if payload.get("resultCode") != 0:
            raise LoginRefused(f"resultCode {payload.get('resultCode')}")
        self.session_id = payload["content"]["session_id"]
        _LOGGER.info("Aiwit REST login OK")
        return payload

    def fetch_servers(self) -> tuple[str, int]:
        if not self.session_id:
            raise RuntimeError("Not logged in")
        self._check_running()
        url = f"{API_BASE}check_session/{self.session_id}/{self.udid}"
        r = requests.get(url, headers=self._base_headers(), timeout=15)
        r.raise_for_status()
        payload = r.json()
        if payload.get("resultCode") != 0:
            raise RuntimeError("check_session failed")
        content = payload.get("content", {})
        if str(content.get("use_kcp")) == "1" and not self._reported_kcp:
            self._reported_kcp = True
            _LOGGER.warning(
                "The Aiwit cloud asks for video and sound of the relay over KCP, which is not "
                "supported: the live view through the cloud may stay black or silent"
            )
        cmd_servers = content.get("cmd_servers") or []
        if not cmd_servers:
            raise RuntimeError("No cmd_servers")
        ip = cmd_servers[0]["ip"]
        port = int(cmd_servers[0]["port"])
        self.msg_ip, self.msg_port = ip, port
        return ip, port

    def refresh_devices(self, *, renew: bool = True) -> None:
        """Read the cameras of the account; a failure keeps the ones already known."""
        try:
            data = self._rest_get(
                lambda: f"{API_BASE}app_group/list_v2/{self.session_id}/{self.udid}",
                renew=renew,
            )
            if data.get("resultCode") != 0:
                raise RuntimeError(f"resultCode {data.get('resultCode')}")
            self._listed_devices = {
                item["device_sn"]: item
                for item in data["content"]["list"]
                if item.get("device_sn")
            }
        except ClientStopped:
            raise
        except (
            requests.RequestException, RuntimeError, ValueError, KeyError,
            TypeError, AttributeError,
        ) as err:
            _LOGGER.warning("Cannot read the camera list: %s", type(err).__name__)
        is_known = self._listed_devices is not None
        self._list_due_at = time.monotonic() + (
            DEVICE_LIST_INTERVAL if is_known else RELOGIN_INTERVAL
        )

    @property
    def listed_devices(self) -> list[str]:
        """The cameras of the account as far as they have been read."""
        return list(self._listed_devices or {})

    def serial_number(self, device_udid: str) -> Optional[str]:
        """Return the serial number that the app shows, None if it is unknown."""
        item = (self._listed_devices or {}).get(device_udid) or {}
        return str(item.get("device_cname") or "") or None

    def _announce_devices(self) -> None:
        """Report the cameras of the account and ask new ones for their status."""
        listed = self._listed_devices or {}
        udids = list(dict.fromkeys([*listed, *self._socket_devices]))
        if self.on_state:
            for udid, item in listed.items():
                self.on_state(udid, {"state": item.get("state")})
        if self._listed_devices is not None and self.on_account_devices:
            self.on_account_devices(udids)
        for udid in udids:
            if udid not in self.known_devices:
                self.known_devices.append(udid)
                self.wakeup_device(udid)

    def _send(self, obj: dict) -> None:
        if not self._sock:
            return
        raw = json.dumps(obj, separators=(",", ":")) + "\n"
        with self._lock:
            try:
                self._sock.sendall(raw.encode("utf-8"))
            except OSError as err:
                _LOGGER.debug("send failed: %s", type(err).__name__)

    def _send_login(self) -> None:
        if not self.socket_key:
            _LOGGER.error("Socket login key is missing (see tools/extract_keys.py)")
            return
        k = "0" + _md5(self.socket_key + self.udid + "login")
        self._send(
            {
                "cmd": "login",
                "udid": self.udid,
                "username": self.username,
                "pushToken": "pushToken",
                "lang": "en",
                "AppName": APP_NAME,
                "k": k,
            }
        )

    def wakeup_device(self, device_udid: str) -> None:
        """Wake device so it pushes device-info / device-properties."""
        self._status_wakes.add(device_udid)
        self._send_wakeup(device_udid)

    def _send_wakeup(self, device_udid: str) -> None:
        self._send({"cmd": "wakeup", "udid": self.udid, "peer": device_udid})

    def start_live(self, device_udid: str) -> None:
        """Wake the camera for a viewer; on_relay gets the address of its video."""
        self.live_devices.add(device_udid)
        self._send_wakeup(device_udid)

    def ping_device(self, device_udid: str) -> None:
        """Keep the session of an awake camera open; it answers with device-info."""
        self._send(
            {
                "cmd": "ping",
                "udid": self.udid,
                "username": self.username,
                "peer": device_udid,
            }
        )

    def finish_live(self, device_udid: str) -> None:
        """Stop watching; the camera goes to sleep when nobody else watches."""
        self.live_devices.discard(device_udid)
        self._finish_preview(device_udid)

    def _finish_preview(self, device_udid: str) -> None:
        self._send({"cmd": "preview-finish", "udid": self.udid, "peer": device_udid})

    def _advance_status_wake(self, device_udid: str, cmd: str) -> None:
        """Ask a camera woken for its status for device-info, then let it sleep."""
        if device_udid not in self._status_wakes:
            return
        if cmd == "device-properties":
            self.ping_device(device_udid)
            return
        self._status_wakes.discard(device_udid)
        if device_udid not in self.live_devices:
            self._finish_preview(device_udid)

    def request_devices_state(self) -> None:
        self._send({"cmd": "devices-state", "udid": self.udid})

    def set_ring_volume(self, device_udid: str, value: int) -> None:
        """Ask for a new volume; the cloud wakes the camera, whose echo confirms it."""
        if not self._sock:
            raise ConnectionError("The Aiwit cloud is not connected")
        self._last_property_target = device_udid
        self._send(
            {
                "cmd": "set-property",
                "udid": self.udid,
                "peer": device_udid,
                "properties": [{"category": "ring_volume", "value": value}],
            }
        )

    def set_motion_level(self, device_udid: str, level: int) -> None:
        """Ask for a new motion level, 0 for no detection.

        The cloud first stores the value; the camera gets it once the cloud has answered.
        """
        if not self._sock:
            raise ConnectionError("The Aiwit cloud is not connected")
        self._last_property_target = device_udid
        request = {
            "udid": self.udid,
            "peer": device_udid,
            "properties": {"PIR": level << 8},
        }
        self._stored_next = {"cmd": "set-property", **request}
        self._send({"cmd": "save-property", **request})

    def format_card(self, device_udid: str) -> None:
        """Erase the SD card; the cloud wakes the camera and passes on its answer."""
        if not self._sock:
            raise ConnectionError("The Aiwit cloud is not connected")
        # The answer to a status request would end the session.
        self._status_wakes.discard(device_udid)
        self._last_format_target = device_udid
        self._send({"cmd": "tf-format", "udid": self.udid, "peer": device_udid})

    def _handle_card_formatted(self, obj: dict) -> None:
        """Pass on the answer of the camera, and a refusal by the cloud.

        An acceptance without `info` only says that the cloud has the request.
        """
        if "err_no" not in obj or (obj["err_no"] == 0 and "info" not in obj):
            return
        device = obj.get("udid")
        if device in (None, "", self.udid):
            device = self._last_format_target
        if device and self.on_card_formatted:
            self.on_card_formatted(device, obj)

    def _handle_property_saved(self, obj: dict) -> None:
        """Send the camera the value that the cloud has stored, or pass on the refusal."""
        request, self._stored_next = self._stored_next, None
        if request is None:
            return
        if obj.get("err_no", 0) == 0:
            self._send(request)
        elif self.on_property_set:
            result = {"values": request["properties"], "ok": False}
            self.on_property_set(request["peer"], result)

    def _handle_property_set(self, obj: dict) -> None:
        """Pass on the echo of the camera, and a refusal by the cloud.

        The cloud accepts a change at once, without naming the camera; only the
        notification that follows proves that the camera applied it.
        """
        is_echo = obj.get("msg_type") == "notification"
        accepted = obj.get("err_no", 0) == 0
        device = obj.get("udid") or self._last_property_target
        if not device or not self.on_property_set or (accepted and not is_echo):
            return
        items = obj.get("properties")
        if isinstance(items, dict):
            values = dict(items)
        else:
            values = {
                item["category"]: item.get("value")
                for item in (items if isinstance(items, list) else [])
                if isinstance(item, dict) and "category" in item
            }
        self.on_property_set(device, {"values": values, "ok": accepted})

    def _rest_get(self, build_url: Callable[[], str], *, renew: bool = True) -> dict:
        """GET JSON; if the cloud rejects the session, renew it and retry once.

        With ``renew`` off the rejection is returned as it is.

        ``build_url`` is re-evaluated after the relogin because the session id
        is part of the URL path.
        """
        for attempt in (1, 2):
            self._check_running()
            session_id = self.session_id
            r = requests.get(build_url(), headers=self._base_headers(), timeout=15)
            r.raise_for_status()
            data = r.json()
            code = data.get("resultCode") if isinstance(data, dict) else None
            if code in (0, None) or attempt == 2 or not renew:
                if code not in (0, None) and renew:
                    _LOGGER.warning(
                        "The cloud refused a request after a new login (resultCode %s)", code
                    )
                return data
            _LOGGER.warning(
                "The cloud refused a request (resultCode %s), logging in again", code
            )
            try:
                self._renew_session(session_id)
            except ClientStopped:
                raise
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("Cannot log in again: %s", type(err).__name__)
                return data
        return {}

    def list_clips(
        self, device_udid: str, date_str: str, type_filter: int = 0, page: int = 1
    ) -> dict:
        """Return the clips of a day.

        type_filter: 0 all, 1 phone, 2 motion, 3 doorbell. A clip has the fields deviceSn,
        fileName, length, type, duration, pk, bucket and endpoint.
        """
        if not self.session_id:
            raise RuntimeError("Not logged in")
        return self._rest_get(
            lambda: (
                f"{API_BASE}oss_get_files_v8/"
                f"{self.session_id}/{date_str}/{device_udid}/{page}/{type_filter}/0"
            )
        )

    def update_properties_rest(self, device_udid: str, properties: dict) -> dict:
        """Change properties of a camera.

        The cloud seems to ignore the change unless the account owns the camera.
        """
        if not self.session_id:
            raise RuntimeError("Not logged in")
        self._check_running()
        data = {"session_id": self.session_id, "device_sn": device_udid}
        for key in (
            "PIR",
            "c_night_mode",
            "nn_sens",
            "bs_track_mode",
            "nn_label",
            "reverse_video",
            "guard_position",
            "ring_volume",
        ):
            if key in properties:
                data[key] = str(properties[key])
        r = requests.post(
            API_BASE + "app_update_property",
            headers=self._base_headers(),
            data=data,
            timeout=15,
        )
        r.raise_for_status()
        result = r.json()
        if isinstance(result, dict) and result.get("resultCode") not in (0, None):
            raise RuntimeError(f"resultCode {result.get('resultCode')}")
        return result

    @staticmethod
    def _thumbnail_name(file_name: str) -> str:
        for ext in (".v6ts", ".ts2", ".ts4", ".js2", ".mAudioTS"):
            if file_name.endswith(ext):
                return file_name[: -len(ext)] + ".jpg"
        return file_name.rsplit(".", 1)[0] + ".jpg"

    def fetch_sts_token(self, oss_endpoint: str) -> dict:
        """Return temporary credentials for the storage of clips."""
        if not self.session_id:
            raise RuntimeError("Not logged in")
        data = self._rest_get(
            lambda: f"{API_BASE}sts/token/{self.session_id}/{oss_endpoint}/9"
        )
        if data.get("resultCode") != 0:
            raise RuntimeError(f"sts/token failed: resultCode {data.get('resultCode')}")
        return data["content"]

    @staticmethod
    def _sign_oss_get(bucket: str, object_key: str, ak_secret: str, security_token: str):
        """Return the date and the signature (OSS v1, HMAC-SHA1) of a download."""
        date_str = formatdate(timeval=None, localtime=False, usegmt=True)
        canonicalized_headers = f"x-oss-security-token:{security_token}\n"
        canonicalized_resource = f"/{bucket}/{object_key}"
        string_to_sign = (
            f"GET\n\n\n{date_str}\n{canonicalized_headers}{canonicalized_resource}"
        )
        signature = base64.b64encode(
            hmac.new(
                ak_secret.encode("utf-8"),
                string_to_sign.encode("utf-8"),
                hashlib.sha1,
            ).digest()
        ).decode("utf-8")
        return date_str, signature

    def fetch_oss_object(self, bucket: str, endpoint: str, object_key: str) -> bytes:
        """Download a private object of the storage.

        Clips take 1 to 3 MB, hence the long timeout.
        """
        sts = self.fetch_sts_token(endpoint)
        ak_id = sts["AccessKeyId"]
        ak_secret = sts["AccessKeySecret"]
        token = sts["SecurityToken"]

        date_str, signature = self._sign_oss_get(bucket, object_key, ak_secret, token)
        headers = {
            "Authorization": f"OSS {ak_id}:{signature}",
            "x-oss-security-token": token,
            "Date": date_str,
            "User-Agent": "aliyun-sdk-android/2.9.5",
        }
        last_err: Exception | None = None
        for scheme in ("https", "http"):
            self._check_running()
            url = f"{scheme}://{bucket}.{endpoint}/{object_key}"
            try:
                r = requests.get(url, headers=headers, timeout=90)
            except requests.RequestException as err:
                last_err = err
                _LOGGER.debug("Download over %s failed: %s", scheme, type(err).__name__)
                continue
            _LOGGER.debug(
                "Download over %s: HTTP %s, %d bytes", scheme, r.status_code, len(r.content)
            )
            if r.status_code == 200 and len(r.content) > 100:
                return r.content
            last_err = RuntimeError(
                f"OSS GET HTTP {r.status_code} for {object_key} ({len(r.content)} bytes)"
            )
        if last_err:
            raise last_err
        raise RuntimeError(f"OSS download failed for {object_key}")

    @staticmethod
    def _parse_clip_timestamp_naive(file_name: str) -> Optional[datetime]:
        """Extract naive YYYYMMDDHHMMSS from an Aiwit TS2 path/name."""
        name = file_name.rsplit("/", 1)[-1]
        stem = name.rsplit(".", 1)[0]
        if len(stem) != 14 or not stem.isdigit():
            return None
        try:
            return datetime.strptime(stem, "%Y%m%d%H%M%S")
        except ValueError:
            return None

    @staticmethod
    def _clip_timestamp_candidates(file_name: str) -> list[datetime]:
        """Possible UTC instants for a filename (local TZ and UTC)."""
        naive = AiwitClient._parse_clip_timestamp_naive(file_name)
        if naive is None:
            return []
        local_tz = _ha_local_timezone()
        out: list[datetime] = [
            naive.replace(tzinfo=local_tz).astimezone(timezone.utc),
            # The hour that the end of daylight saving time repeats.
            naive.replace(tzinfo=local_tz, fold=1).astimezone(timezone.utc),
            naive.replace(tzinfo=timezone.utc),
        ]
        # De-duplicate while preserving order
        seen: set[datetime] = set()
        uniq: list[datetime] = []
        for dt in out:
            if dt not in seen:
                seen.add(dt)
                uniq.append(dt)
        return uniq

    @staticmethod
    def _parse_metadata_timestamp(value: Any) -> Optional[datetime]:
        """Best-effort parse of a cloud clip timestamp field."""
        if value is None:
            return None
        if isinstance(value, (int, float)):
            # Aiwit APIs may expose Unix seconds or milliseconds.
            seconds = float(value)
            if seconds > 10_000_000_000:
                seconds /= 1000.0
            if 946684800 <= seconds <= 4102444800:
                return datetime.fromtimestamp(seconds, tz=timezone.utc)
            return None
        if not isinstance(value, str):
            return None
        text = value.strip()
        if not text:
            return None
        if text.isdigit():
            return AiwitClient._parse_metadata_timestamp(int(text))
        try:
            if text.endswith("Z"):
                text = text[:-1] + "+00:00"
            # Support "YYYY-MM-DD HH:MM:SS"
            if " " in text and "T" not in text:
                text = text.replace(" ", "T", 1)
            dt = datetime.fromisoformat(text)
            if dt.tzinfo is None:
                # Naive cloud "time" is wall-clock in HA local TZ, not UTC.
                dt = dt.replace(tzinfo=_ha_local_timezone())
            return dt.astimezone(timezone.utc)
        except ValueError:
            return None

    @classmethod
    def _clip_metadata_datetime(cls, clip: dict[str, Any]) -> Optional[datetime]:
        """Find a usable timestamp if the cloud exposes one separately."""
        for key in (
            "timestamp",
            "startTime",
            "start_time",
            "createTime",
            "create_time",
            "fileTime",
            "file_time",
            "time",
        ):
            dt = cls._parse_metadata_timestamp(clip.get(key))
            if dt is not None:
                return dt
        return None

    def find_event_clip(
        self,
        device_udid: str,
        event_timestamp: datetime,
        *,
        type_filter: int = 0,
        max_delta_seconds: int = 15 * 60,
    ) -> Optional[dict[str, Any]]:
        """Find the cloud clip matching an event timestamp.

        The filename timestamp is the primary discriminator. If the cloud
        also exposes a parseable timestamp field, it is used as a secondary
        cross-check. A stale "latest clip" is never accepted merely because
        it is the newest clip currently visible to the API.
        """
        if event_timestamp.tzinfo is None:
            event_timestamp = event_timestamp.replace(tzinfo=timezone.utc)
        event_timestamp = event_timestamp.astimezone(timezone.utc)

        # Normally the event and clip share a date. Check adjacent dates only
        # around midnight to handle delayed cloud publication safely.
        # Search cloud by UTC day and by HA-local day (filename is wall-clock).
        local_tz = _ha_local_timezone()
        event_local = event_timestamp.astimezone(local_tz)
        dates = {
            event_timestamp.strftime("%Y%m%d"),
            event_local.strftime("%Y%m%d"),
        }
        for base in (event_timestamp, event_local):
            if base.hour == 0 and base.minute < 15:
                dates.add((base - timedelta(days=1)).strftime("%Y%m%d"))
            if base.hour == 23 and base.minute >= 45:
                dates.add((base + timedelta(days=1)).strftime("%Y%m%d"))

        candidates: list[tuple[float, float, dict[str, Any]]] = []
        for date_str in dates:
            try:
                data = self.list_clips(device_udid, date_str, type_filter=type_filter)
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("Cannot list the clips of %s: %s", date_str, type(err).__name__)
                continue

            content = data.get("content")
            clips = content.get("items") if isinstance(content, dict) else content
            for clip in clips or []:
                if not isinstance(clip, dict):
                    continue
                file_name = str(clip.get("fileName") or "")
                clip_dts = self._clip_timestamp_candidates(file_name)
                if not clip_dts:
                    continue

                # Prefer the interpretation (local TZ vs UTC) closest to the event.
                name_delta = min(
                    abs((dt - event_timestamp).total_seconds()) for dt in clip_dts
                )
                if name_delta > max_delta_seconds:
                    continue

                meta_dt = self._clip_metadata_datetime(clip)
                meta_delta = (
                    abs((meta_dt - event_timestamp).total_seconds())
                    if meta_dt is not None
                    else 0.0
                )

                # The separate timestamp is advisory, its time zone is uncertain.
                if meta_dt is not None and meta_delta > max_delta_seconds:
                    meta_delta = name_delta

                candidates.append((name_delta, meta_delta, clip))

        if not candidates:
            _LOGGER.debug("No clip within %s s of the event", max_delta_seconds)
            return None

        candidates.sort(key=lambda item: (item[0], item[1], str(item[2].get("fileName", ""))))
        name_delta, meta_delta, clip = candidates[0]
        _LOGGER.debug("Found a clip %.1f s from the event", name_delta)
        return clip

    def fetch_event_thumbnail_ex(
        self, device_udid: str, event_timestamp: datetime
    ) -> Optional[tuple[bytes, str]]:
        """Return the thumbnail of the clip of an event, and the file name of the clip.

        The window is tight so that another clip is never taken for the event.
        """
        clip = self.find_event_clip(
            device_udid, event_timestamp, type_filter=0, max_delta_seconds=120
        )
        if not clip:
            return None
        file_name = str(clip.get("fileName") or "")
        bucket = str(clip.get("bucket") or "")
        endpoint = str(clip.get("endpoint") or "")
        if not (file_name and bucket and endpoint):
            return None
        try:
            data = self.fetch_oss_object(bucket, endpoint, self._thumbnail_name(file_name))
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Cannot download a thumbnail: %s", type(err).__name__)
            return None
        return data, file_name

    def fetch_latest_thumbnail(self, device_udid: str) -> Optional[bytes]:
        """Return the thumbnail of the latest clip of today."""
        try:
            today = time.strftime("%Y%m%d")
            data = self.list_clips(device_udid, today, type_filter=0)
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Cannot list the clips: %s", type(err).__name__)
            return None

        content = data.get("content")
        clips = content.get("items") if isinstance(content, dict) else content
        if not clips:
            return None
        clips = sorted(clips, key=lambda c: c.get("fileName", ""), reverse=True)
        clip = clips[0]
        file_name = str(clip.get("fileName") or "")
        bucket = str(clip.get("bucket") or "")
        endpoint = str(clip.get("endpoint") or "")
        if not (file_name and bucket and endpoint):
            return None
        try:
            return self.fetch_oss_object(bucket, endpoint, self._thumbnail_name(file_name))
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Cannot download a thumbnail: %s", type(err).__name__)
            return None

    def _heartbeat_loop(self) -> None:
        while self._running:
            time.sleep(self.heartbeat_interval)
            if not self._running:
                break
            self._hb_counter += 1
            self._send(
                {"cmd": "heartbeat", "udid": self.udid, "sn": self._hb_counter}
            )
            if time.monotonic() >= self._list_due_at:
                try:
                    # Only an account whose cameras are unknown is worth a login.
                    self.refresh_devices(renew=self._listed_devices is None)
                except ClientStopped:
                    break
                self._announce_devices()

    def _read_loop(self) -> None:
        buf = b""
        while self._running and self._sock:
            try:
                chunk = self._sock.recv(4096)
            except OSError:
                break
            if not chunk:
                break
            buf += chunk
            while buf:
                try:
                    text = buf.decode("utf-8", errors="ignore")
                    obj, idx = json.JSONDecoder().raw_decode(text)
                except (json.JSONDecodeError, UnicodeDecodeError):
                    break
                self._handle_message(obj)
                consumed = text[:idx].encode("utf-8")
                buf = buf[len(consumed) :].lstrip(b"\n\r\x00 ")

        self._running = False
        if self.on_disconnected:
            try:
                self.on_disconnected()
            except Exception:  # noqa: BLE001
                _LOGGER.exception("on_disconnected error")

    def _handle_message(self, obj: dict) -> None:
        cmd = obj.get("cmd") or ""

        if cmd == "login":
            if obj.get("err_no", -1) == 0:
                _LOGGER.info("Aiwit socket login OK")
                self._send({"cmd": "devices-state", "udid": self.udid})
                if self.on_connected:
                    try:
                        self.on_connected()
                    except Exception:  # noqa: BLE001
                        _LOGGER.exception("on_connected error")
                self._socket_devices = [
                    d["udid"] for d in obj.get("devices") or [] if d.get("udid")
                ]
                self._announce_devices()
            else:
                _LOGGER.warning(
                    "Aiwit socket login refused (err_no %s)", obj.get("err_no")
                )
            return

        if cmd in ("preview-start", "wakeup"):
            wtype = (obj.get("wakeup_type") or "").upper()
            device = (
                obj.get("udid")
                or obj.get("peer")
                or (self.known_devices[0] if self.known_devices else None)
            )
            if not device:
                return
            if wtype in ("RING", "PIR"):
                self._status_wakes.discard(device)
            if not obj.get("err_no") and obj.get("pk") and self.on_relay:
                try:
                    self.on_relay(device, obj)
                except Exception:  # noqa: BLE001
                    _LOGGER.exception("on_relay error")
            if wtype == "RING" and self.on_ring:
                try:
                    self.on_ring(device, obj)
                except Exception:  # noqa: BLE001
                    _LOGGER.exception("on_ring error")
            elif wtype == "PIR" and self.on_pir:
                try:
                    self.on_pir(device, obj)
                except Exception:  # noqa: BLE001
                    _LOGGER.exception("on_pir error")
            return

        if cmd == "save-property":
            if "msg_type" not in obj:
                self._handle_property_saved(obj)
            return

        if cmd == "set-property":
            self._handle_property_set(obj)
            return

        if cmd == "tf-format":
            self._handle_card_formatted(obj)
            return

        if cmd == "device-info":
            device = obj.get("udid")
            info = dict(obj.get("info") or obj)
            if device and self.on_device_info:
                if "battery_level" in info:
                    pct, charging = decode_battery_level(info["battery_level"])
                    info["battery_percent"] = pct
                    info["battery_charging"] = charging
                try:
                    self.on_device_info(device, info)
                except Exception:  # noqa: BLE001
                    _LOGGER.exception("on_device_info error")
            if device:
                self._advance_status_wake(device, cmd)
            return

        if cmd == "device-properties":
            device = obj.get("udid")
            props = obj.get("properties") or obj
            if device and self.on_device_properties:
                try:
                    self.on_device_properties(device, props)
                except Exception:  # noqa: BLE001
                    _LOGGER.exception("on_device_properties error")
            if device:
                self._advance_status_wake(device, cmd)
            return

        if cmd == "kickout-app":
            _LOGGER.warning(
                "The Aiwit cloud ended the session: another client uses the account. Use a "
                "separate account for Home Assistant. The next attempt is in %d s",
                RELOGIN_INTERVAL,
            )
            self._kicked_out = True
            self._cleanup_socket()
            return

        if cmd in ("device-state", "devices-state", "device-heartbeat"):
            device = obj.get("udid")
            if device and self.on_state:
                try:
                    self.on_state(device, obj)
                except Exception:  # noqa: BLE001
                    _LOGGER.exception("on_state error")
            for d in obj.get("devices") or []:
                udid = d.get("udid")
                if udid and self.on_state:
                    try:
                        self.on_state(udid, d)
                    except Exception:  # noqa: BLE001
                        _LOGGER.exception("on_state error")

    def connect_once(self) -> None:
        self._kicked_out = False
        session_id = self.session_id
        try:
            ip, port = self.fetch_servers()
        except ClientStopped:
            raise
        except RuntimeError:
            self._renew_session(session_id)
            ip, port = self.fetch_servers()
        self.refresh_devices()
        self._check_running()
        self._sock = socket.create_connection((ip, port), timeout=10)
        self._check_running()
        self._sock.settimeout(None)
        self._running = True
        self._send_login()
        t_hb = threading.Thread(
            target=self._heartbeat_loop, name="aiwit-hb", daemon=True
        )
        t_rd = threading.Thread(
            target=self._read_loop, name="aiwit-rd", daemon=True
        )
        self._threads = [t_hb, t_rd]
        t_hb.start()
        t_rd.start()
        for t in self._threads:
            t.join()

    def start_background(self) -> None:
        """Start reconnect loop in a daemon thread (for Home Assistant)."""
        if self._main_thread and self._main_thread.is_alive():
            return
        self._check_running()

        def _loop() -> None:
            backoff = self.reconnect_delay
            max_backoff = 300.0
            while not self._stopped.is_set():
                try:
                    self.connect_once()
                    backoff = self.reconnect_delay
                except ClientStopped:
                    break
                except Exception as err:  # noqa: BLE001
                    _LOGGER.warning("Aiwit connection error: %s", type(err).__name__)
                    if isinstance(err, LoginRefused) and self.on_login_refused:
                        self.on_login_refused()
                finally:
                    self._cleanup_socket()
                if self._stopped.is_set():
                    break
                # An earlier login would end the session of the other client in turn.
                delay = RELOGIN_INTERVAL if self._kicked_out else backoff
                _LOGGER.debug("Aiwit reconnecting in %.1fs", delay)
                if self._stopped.wait(delay):
                    break
                backoff = min(backoff * 2, max_backoff)

        self._main_thread = threading.Thread(
            target=_loop, name="aiwit-main", daemon=True
        )
        self._main_thread.start()

    def stop(self) -> None:
        """Disconnect for good: a stopped client never contacts the cloud again.

        A login on its way is awaited, because it would end the session of a successor.
        """
        self._stopped.set()
        self._running = False
        self._cleanup_socket()
        if self._login_lock.acquire(timeout=LOGIN_WAIT):
            self._login_lock.release()

    def _cleanup_socket(self) -> None:
        if self._sock:
            try:
                self._sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
