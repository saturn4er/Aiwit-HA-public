"""The upload of a picture as the vendor's storage (Aliyun OSS) takes and answers it."""

from __future__ import annotations

import base64
from collections.abc import Callable
from datetime import datetime
from email.utils import formatdate
import hashlib
import re
import secrets

# The camera pings the endpoint and uploads to "<bucket>.<endpoint>".
STORAGE_BUCKET = "britain"
STORAGE_ENDPOINT = "oss-eu-west-1.aliyuncs.com"
UPLOAD_HOST = f"{STORAGE_BUCKET}.{STORAGE_ENDPOINT}"
STORAGE_HOSTS = (UPLOAD_HOST, STORAGE_ENDPOINT)


def _filler(label: bytes, size: int) -> str:
    """Return `size` characters of base64, always the same for a label."""
    return base64.b64encode(hashlib.shake_256(label).digest(size * 3 // 4)).decode()


# Credentials that open nothing. The camera needs them in the vendor's shape to sign its
# uploads, and the receiver does not check the signature.
OSS_INFO = {
    "access_key_id": "STS.HomeAssistantLocalDummy01",
    "access_key_secret": _filler(b"aiwit secret", 44),
    "security_token": f"CAIS{_filler(b'aiwit token', 608)}AA==",
    "endpoint": "oss-eu-central-1.aliyuncs.com",
    "bucket": "de-iot-km-2",
    "oss_from_id": 5,
}
OSS_PK = "aiwitLocalStore1"

# The camera's pictures take 45 to 48 KB.
MAX_PICTURE = 256 * 1024
_PATH = re.compile(r"/download/([^/?]+)/(\d{8}_\d{6})\.jpg")
_JPEG_START, _JPEG_END = b"\xff\xd8", b"\xff\xd9"
_JPEG_SCAN = 0xDA
# Start of a frame: baseline, extended or progressive.
_JPEG_FRAMES = (0xC0, 0xC1, 0xC2)


def _crc64_table() -> tuple[int, ...]:
    table = []
    for value in range(256):
        for _ in range(8):
            value = value >> 1 ^ (0xC96C5795D7870F42 if value & 1 else 0)
        table.append(value)
    return tuple(table)


_CRC64 = _crc64_table()


def crc64(data: bytes) -> int:
    """CRC-64/XZ, the checksum in the answers of the storage."""
    crc = 0xFFFFFFFFFFFFFFFF
    for byte in data:
        crc = _CRC64[(crc ^ byte) & 0xFF] ^ crc >> 8
    return crc ^ 0xFFFFFFFFFFFFFFFF


def is_jpeg(data: bytes) -> bool:
    """Tell whether data is a whole JPEG with a size; padding after its end is allowed."""
    if not data.startswith(_JPEG_START):
        return False
    has_size = False
    position = len(_JPEG_START)
    while position + 4 <= len(data) and data[position] == 0xFF:
        marker = data[position + 1]
        length = int.from_bytes(data[position + 2 : position + 4])
        if length < 2:
            return False
        if marker in _JPEG_FRAMES:
            size = data[position + 5 : position + 9]
            has_size = len(size) == 4 and any(size[:2]) and any(size[2:])
        position += 2 + length
        if marker == _JPEG_SCAN:
            return has_size and data.find(_JPEG_END, position) > 0
    return False


def oss_headers(picture: bytes, elapsed: float) -> dict[str, str]:
    """Headers of the storage's answer to an upload."""
    digest = hashlib.md5(picture, usedforsecurity=False)
    return {
        "Server": "AliyunOSS",
        "Date": formatdate(usegmt=True),
        "x-oss-request-id": secrets.token_hex(12).upper(),
        "ETag": f'"{digest.hexdigest().upper()}"',
        "x-oss-hash-crc64ecma": str(crc64(picture)),
        "Content-MD5": base64.b64encode(digest.digest()).decode(),
        "x-oss-server-time": str(round(elapsed * 1000)),
    }


def check_upload(
    method: str, path: str, length: str | None, accepts: Callable[[str], bool]
) -> tuple[int, str, datetime]:
    """Return the status for an upload request, and the camera and time that it names."""
    match = _PATH.fullmatch(path)
    if method != "PUT" or match is None:
        return 404, "", datetime.min
    uid = match[1]
    try:
        named = datetime.strptime(match[2], "%Y%m%d_%H%M%S")
    except ValueError:
        return 404, uid, datetime.min
    if not accepts(uid):
        return 403, uid, named
    length = length or ""
    if not (length.isascii() and length.isdecimal()):
        return 411, uid, named
    if len(length) > 9 or int(length) > MAX_PICTURE:
        return 413, uid, named
    return 200, uid, named
