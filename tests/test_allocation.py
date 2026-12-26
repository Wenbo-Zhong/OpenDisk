import json
import struct
import subprocess
import sys
from threading import Event
from concurrent.futures import CancelledError

import pytest
from opendisk.allocation import assess
from opendisk.image import inspect
from test_ntfs import sample as ntfs, file, resident
from test_exfat import sample as exfat
from test_fat import sample as fat


def runs(start, size, fragment=False):
    a = bytearray(72)
    struct.pack_into("<IIB", a, 0, 128, 72, 1)
    struct.pack_into("<QH", a, 24, int(fragment), 64)
    struct.pack_into("<QQQ", a, 40, 1024 if fragment else 512, size, size)
    a[64:67] = bytes([17, 1, start])
    if fragment:
        a[67:70] = bytes([17, 1, 10])
    return a


@pytest.mark.parametrize("occupied", [False, True])
@pytest.mark.parametrize("external", [False, True])
def test_ntfs(tmp_path, occupied, external):
    data = ntfs()
    bits = bytearray([255] * 16)
    bits[10] &= 254
    if not occupied:
        bits[11] &= 251
    data[70 * 512 : 70 * 512 + 16] = bits
    attr = runs(70, 16) if external else resident(128, bits)
    data[16 * 512 : 18 * 512] = file(6, "$Bitmap", extra=attr)
    data[51 * 512 : 53 * 512] = file(18, "part.bin", flags=0, extra=runs(80, 900, True))
    path = tmp_path / "ntfs.img"
    path.write_bytes(data)
    report = assess(inspect(path), 51 * 512)
    assert report["status"] == ("conflict" if occupied else "free")
    assert report["allocated_clusters"] == int(occupied)
    assert report["checked_clusters"] == 2
    assert path.read_bytes() == data
    data[16 * 512 + 510] ^= 1
    path.write_bytes(data)
    assert assess(inspect(path), 51 * 512)["status"] == "unknown"


@pytest.mark.parametrize("mode", ["free", "conflict", "invalid", "duplicate"])
def test_exfat(tmp_path, mode):
    data = exfat()
    base = 25 * 512
    for i in range(1, 15):
        data[base + 32 * i] = 0xA0
    struct.pack_into("<IQ", data, base + 20, 6, 13)
    struct.pack_into("<I", data, 24 * 512 + 24, 0xFFFFFFFF)
    data[29 * 512] = 0b11011 | (64 if mode == "conflict" else 0)
    if mode == "invalid":
        data[29 * 512] = 0
    if mode == "duplicate":
        data[base + 32] = 0x81
    path = tmp_path / "sample.img"
    path.write_bytes(data)
    report = assess(inspect(path), 26 * 512)
    assert report["status"] == ("unknown" if mode in ("invalid", "duplicate") else mode)
    assert path.read_bytes() == data


@pytest.mark.parametrize("is32", [False, True])
def test_fat_cli(tmp_path, is32):
    path = tmp_path / "test.img"
    root = fat(path, is32, True)
    result = json.loads(
        subprocess.check_output(
            [
                sys.executable,
                "-X",
                "utf8",
                "-m",
                "opendisk",
                "allocation",
                str(path),
                str(root + 32),
                "--part",
                "1",
            ]
        )
    )
    assert result["status"] == "partial" and result["total_clusters"] == 2
    with path.open("r+b") as f:
        f.seek(512 + (32 if is32 else 1) * 512 + 8 * (4 if is32 else 2))
        f.write(b"\xff" * 4)
    assert assess(inspect(path), root + 32, 1)["status"] == "conflict"


def test_limits(tmp_path):
    p = tmp_path / "n.img"
    p.write_bytes(ntfs())
    d = inspect(p)
    assert assess(d, 38 * 512)["status"] == "resident"
    assert assess(d, 51 * 512)["status"] == "unknown"
    with pytest.raises(ValueError):
        assess(d, -1)
    stop = Event()
    stop.set()
    with pytest.raises(CancelledError):
        assess(d, 38 * 512, cancel=stop)
