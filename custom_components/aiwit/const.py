"""Constants for the Aiwit / EKEN integration."""

DOMAIN = "aiwit"

CONF_USERNAME = "username"
CONF_PASSWORD = "password"
CONF_UDID = "udid"
# Vendor client keys: NOT shipped with this repository. The user extracts them
# from the official app with tools/extract_keys.py and enters them at setup.
CONF_LOGIN_SIGN_KEY = "login_sign_key"
CONF_SOCKET_KEY = "socket_key"
CONF_THUMBNAIL_PATH = "thumbnail_path"
CONF_MODE = "mode"
MODE_CLOUD = "cloud"
MODE_FULL_LOCAL = "full_local"
CONF_ADVERTISE_IP = "advertise_ip"
CONF_UPSTREAM_DNS = "upstream_dns"
CONF_RTSP_PORT = "rtsp_port"
CONF_RTSP_LAN = "rtsp_lan"
CONF_MAX_WATCH_MINUTES = "max_watch_minutes"  # 0 = unlimited
CONF_DNS_SERVER = "dns_server"
CONF_EVENT_PICTURES = "event_pictures"
CONF_MOTION_PICTURE_INTERVAL = "motion_picture_interval"  # minutes
CONF_PROXY_PORT_80 = "proxy_port_80"  # a reverse proxy serves port 80
CONF_STORAGE_CONFIRMED = "storage_confirmed"  # the router's record is known to work
CONF_LOCAL_UDID = "local_udid"  # paired camera of the full-local mode

DEFAULT_UPSTREAM_DNS = "1.1.1.1"
# The name that the camera asks for its servers.
CAMERA_HOST = "api.gdxp.com"
DEFAULT_RTSP_PORT = 8654
DEFAULT_MAX_WATCH_MINUTES = 10
DEFAULT_MOTION_PICTURE_INTERVAL = 5

MANUFACTURER = "Aiwit"
DEFAULT_MODEL = "Doorbell"

# Event auto-off delay (seconds) — ring/motion stay ON briefly then OFF
RING_OFF_DELAY = 5
# A sleeping camera first has to be woken by the cloud.
RING_VOLUME_TIMEOUT = 20
# The camera answers about 20 s after the request to format its SD card.
FORMAT_TIMEOUT = 60
# How long a sleeping camera may take to register after it is woken for a command.
COMMAND_WAKE_TIMEOUT = 60
# Seconds without another change of a setting until a sleeping camera is woken for it.
CHANGE_WAKE_DELAY = 2
# The cloud lets a camera sleep that nobody pings.
FORMAT_PING_INTERVAL = 3
# Seconds after the start at which a camera that has not reported yet is woken again.
STATUS_RETRY_DELAYS = (60, 300, 900)
MOTION_OFF_DELAY = 30

# The cloud publishes the clip of an event, and with it the thumbnail, some time after it.
THUMBNAIL_FETCH_DELAY = 10
THUMBNAIL_RETRY_DELAY = 5
THUMBNAIL_RETRIES = 16

EVENT_AIWIT = "aiwit_event"
EVENT_THUMBNAIL = "aiwit_thumbnail_ready"
# Default folder of the pictures, below the configuration folder.
PICTURE_FOLDER = "aiwit"

# Motion level of the camera: how slowly it reacts to motion, and 0 for no detection.
MOTION_DELAY_MIN = 1
MOTION_DELAY_MAX = 25
# The camera reports this level also when a lower one is set.
LOWEST_REPORTED_LEVEL = 3

# The app sets the accuracy of the human detection with a slider from 15 to 50 and shows
# three zones. Each level is written as a value from the middle of its zone.
NN_SENS_LEVELS = {"low": 20, "standard": 33, "high": 45}
NN_SENS_MIN = 15
NN_SENS_STANDARD_FROM = 27
NN_SENS_HIGH_FROM = 39


def device_name(udid: str) -> str:
    return f"Aiwit {udid[-8:]}"


def nn_sens_level(value: int | None) -> str | None:
    """Return the zone of the slider that a value lies in, None if it lies in none."""
    if value is None or value < NN_SENS_MIN:
        return None
    if value < NN_SENS_STANDARD_FROM:
        return "low"
    return "standard" if value < NN_SENS_HIGH_FROM else "high"
