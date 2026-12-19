import json
import struct
import sys
from pathlib import Path

import pytest
from test_control import PK, REGISTER, UID
from test_media import push, session_bodies

sys.path.append(str(Path(__file__).parents[2] / "tools"))
import session_report  # noqa: E402

CAMERA, SERVER = "10.0.0.2", "10.0.0.1"


class Capture:
    """Writes a pcap file of raw IPv4 packets."""

    def __init__(self):
        self.data = struct.pack("<IHHiIII", 0xA1B2C3D4, 2, 4, 0, 0, 65535, 101)
        self.sequences = {}

    def add(self, time, source, target, payload, udp=False, sequence=None):
        ports = struct.pack(">HH", source[1], target[1])
        if udp:
            body = ports + struct.pack(">HH", 8 + len(payload), 0) + payload
        else:
            key = (source, target)
            if sequence is None:
                sequence = self.sequences.get(key, 1)
                self.sequences[key] = sequence + len(payload)
            body = ports + struct.pack(">IIBBHHH", sequence, 0, 5 << 4, 0, 0, 0, 0)
            body += payload
        header = struct.pack(
            ">BBHHHBBH4B4B",
            *(0x45, 0, 20 + len(body), 0, 0, 64, 17 if udp else 6, 0),
            *map(int, source[0].split(".")),
            *map(int, target[0].split(".")),
        )
        frame = header + body
        micro = round(time * 1_000_000)
        self.data += struct.pack(
            "<IIII", micro // 1_000_000, micro % 1_000_000, len(frame), len(frame)
        )
        self.data += frame

    def command(self, time, port, message, from_camera=True):
        ends = [(CAMERA, port), (SERVER, 8888)]
        source, target = ends if from_camera else ends[::-1]
        self.add(time, source, target, json.dumps(message).encode() + b"\n")

    def wake(self, time, port, crashes, reason=8, kind="WIFI"):
        hello = {**REGISTER, "poweron_reason": reason, "wakeup_type": kind}
        self.command(time, port, hello)
        session = {"what": 131090, "pk": PK, "video_port": 34038}
        self.command(time + 0.01, port, session, from_camera=False)
        counters = [value << 16 for value in crashes]
        status = {"what": 131087, "info": {"reset_counnts": counters}}
        self.command(time + 0.2, port, status)

    def video(self, time, frames):
        for sn, body in enumerate(session_bodies(frames)):
            self.add(
                time + sn * 0.1, (CAMERA, 5000), (SERVER, 34038), push(sn, body), True
            )

    def http(self, time, request):
        self.add(time, (CAMERA, 6000), (SERVER, 8100), request)


@pytest.fixture
def capture(tmp_path):
    """One session that crashes and one that ends with the camera going to sleep."""
    capture = Capture()
    capture.wake(100.0, 4001, [5, 1])
    capture.http(100.3, f"GET /device_check/{UID} HTTP/1.1\r\n\r\n".encode())
    login = b"\x80\x62" + bytes(10)
    for body in (b'{"cmd":"login"}', b'{"cmd":"login","localIP":"x"}'):
        capture.add(100.4, (CAMERA, 5001), (SERVER, 17051), login + body, True)
    capture.video(100.5, 10)
    capture.wake(112.0, 4002, [6, 1], reason=16, kind="OTHER")
    capture.command(114.0, 4002, {"what": 131100})
    capture.wake(200.0, 4003, [6, 1])
    capture.video(200.5, 20)
    capture.http(201.0, b"GET /device_check/TEST HTTP/1.1\r\n\r\n")
    capture.command(240.0, 4003, {"what": 131100})
    capture.wake(300.0, 4004, [6, 1])
    path = tmp_path / "live.pcap"
    path.write_bytes(capture.data)
    return path


def test_crash_and_clean_session(capture):
    crashed, clean, last = session_report.analyze([capture])
    assert (crashed.verdict, clean.verdict, last.verdict) == ("CRASH", "CLEAN", "OPEN")
    assert (crashed.fetched, clean.fetched) == (True, False)
    assert (crashed.frames, clean.frames) == (10, 20)
    assert crashed.bad_records == clean.bad_records == 0
    assert clean.media_seconds == pytest.approx(2.0)
    assert (crashed.new_crashes, clean.new_crashes) == (1, 0)
    assert (crashed.next_poweron_reason, clean.next_poweron_reason) == (16, 8)
    assert crashed.stun == {"login-stun": 1, "login-p2p": 1}


def test_report_has_no_identifiers_or_keys(capture, capsys):
    assert session_report.main([str(capture), "--json"]) == 0
    assert session_report.main([str(capture)]) == 0
    output = capsys.readouterr().out
    assert "CRASH" in output
    for secret in (UID, PK, REGISTER["mac"], CAMERA, SERVER):
        assert secret not in output


@pytest.mark.parametrize(
    "before, after, crashes",
    [
        ([5, 1, 2, 3], [5, 1, 2, 3], 0),
        ([5, 1, 2, 3], [7, 1, 2, 3], 2),
        ([49, 33, 24, 38], [0, 49, 33, 24], 0),
        ([48, 33, 24, 38], [2, 49, 33, 24], 3),
        (None, [1, 0, 0, 0], None),
    ],
)
def test_new_crashes_across_midnight(before, after, crashes):
    session = session_report.Session(0, "WIFI", 8)
    session.crashes_before, session.crashes_after = before, after
    assert session.new_crashes == crashes


def test_annexb_joins_fragments():
    payloads = [b"\x67\x01", b"\x7c\x85abc", b"\x7c\x05de", b"\x7c\x45f"]
    expected = b"\0\0\0\1\x67\x01" + b"\0\0\0\1\x65abcdef"
    assert session_report.to_annexb(payloads) == expected
