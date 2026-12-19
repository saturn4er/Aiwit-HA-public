"""Decodes a clip of the vendor cloud (.ts2) to H.264 and AAC, and remuxes it to MP4.

A clip is a list of frames: the magic D1 1D, a header of 28 bytes with the marker CD AB, and
a payload padded to 16 bytes. The payload is encrypted with AES-128-CBC; the key of the clip
is the initialization vector too. Frames hold H.264 NAL units or AAC in ADTS.
"""

from __future__ import annotations

import logging
import struct
import subprocess
from pathlib import Path

from cryptography.hazmat.backends import default_backend
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

_LOGGER = logging.getLogger(__name__)

HEADER_LEN = 28
MAGIC = b"\xd1\x1d"

# The type byte of the header.
TYPE_VIDEO_P = 0x01
TYPE_AUDIO = 0x02
TYPE_VIDEO_IDR = 0x05


def align16(n: int) -> int:
    return (n + 15) & ~15


def aes_cbc_decrypt(blob: bytes, key: bytes, iv: bytes) -> bytes:
    if len(blob) % 16:
        raise ValueError(f"ciphertext length {len(blob)} not multiple of 16")
    dec = Cipher(algorithms.AES(key), modes.CBC(iv), backend=default_backend()).decryptor()
    return dec.update(blob) + dec.finalize()


def parse_and_decrypt(data: bytes, pk: bytes) -> tuple[bytes, bytes]:
    """Return the H.264 stream (Annex B) and the AAC stream (ADTS)."""
    if len(pk) != 16:
        raise ValueError(f"pk must be 16 bytes, got {len(pk)}")

    video = bytearray()
    audio = bytearray()
    i = 0
    n_frames = n_video = n_audio = 0

    while i < len(data) - HEADER_LEN:
        if data[i : i + 2] != MAGIC or data[i + 3] != 0x1C:
            i += 1
            continue

        typ = data[i + 2]
        size = struct.unpack_from("<I", data, i + 8)[0]
        al = align16(size)

        if i + HEADER_LEN + al > len(data):
            _LOGGER.debug("The clip ends in the middle of a frame")
            break

        payload = data[i + HEADER_LEN : i + HEADER_LEN + al]
        i += HEADER_LEN + al
        n_frames += 1

        if al < 16:
            continue

        try:
            dec = aes_cbc_decrypt(payload, pk, pk)[:size]
        except ValueError:
            _LOGGER.debug("Cannot decrypt a frame of type %d", typ)
            continue

        if typ in (TYPE_VIDEO_P, TYPE_VIDEO_IDR):
            n_video += 1
            j = dec.find(b"\x00\x00\x00\x01")
            if j < 0:
                j = dec.find(b"\x00\x00\x01")
            if j >= 0:
                video += dec[j:]
            elif dec and (dec[0] & 0x1F) in (1, 5, 7, 8):
                video += b"\x00\x00\x00\x01" + dec

        elif typ == TYPE_AUDIO:
            n_audio += 1
            audio += dec

    _LOGGER.debug("Decoded a clip: %d frames, %d video, %d audio", n_frames, n_video, n_audio)
    return bytes(video), bytes(audio)


def remux_mp4(
    h264_path: Path,
    mp4_path: Path,
    aac_path: Path | None = None,
    fps: int = 15,
) -> bool:
    """Write the streams to an MP4 file; tell whether it worked."""
    cmd = [
        "ffmpeg",
        "-y",
        "-fflags",
        "+genpts",
        "-r",
        str(fps),
        "-i",
        str(h264_path),
    ]
    if aac_path is not None and aac_path.exists() and aac_path.stat().st_size > 0:
        cmd += ["-i", str(aac_path), "-c:v", "copy", "-c:a", "copy"]
    else:
        cmd += ["-c:v", "copy"]
    cmd += ["-movflags", "+faststart", str(mp4_path)]

    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    except FileNotFoundError:
        _LOGGER.error("ffmpeg is missing")
        return False
    if r.returncode != 0:
        _LOGGER.error("ffmpeg failed: %s", r.stderr[-500:])
        return False
    return True
