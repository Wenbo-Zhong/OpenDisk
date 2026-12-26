import struct
import json
import subprocess
import sys
from threading import Event
from concurrent.futures import CancelledError
import pytest

from opendisk import fat, image


def entry(name, attr, cluster, size=0):
    e = bytearray(32)
    assert len(name) == 11
    e[:11] = name
    e[11] = attr
    struct.pack_into("<HI", e, 26, cluster, size)
    return e


def sample(path, is32=False, partition=False, cycle=False):
    base = 512 if partition else 0
    n = 67000 if is32 else 5000
    fatsize = 530 if is32 else 20
    reserved = 32 if is32 else 1
    root = base + (reserved + fatsize) * 512
    boot = bytearray(512)
    boot[:3] = b"\xeb\x3c\x90"
    boot[510:] = b"\x55\xaa"
    struct.pack_into(
        "<HBHBHH", boot, 11, 512, 1, reserved, 1, 0 if is32 else 16, 0 if is32 else n
    )
    if is32:
        struct.pack_into("<II", boot, 32, n, fatsize)
        struct.pack_into("<I", boot, 44, 2)
    else:
        struct.pack_into("<H", boot, 22, fatsize)
    with path.open("wb") as f:
        f.truncate(base + n * 512)
        if partition:
            mbr = bytearray(512)
            mbr[510:] = b"\x55\xaa"
            struct.pack_into("<B3xII", mbr, 450, 12 if is32 else 6, 1, n)
            f.write(mbr)
        f.seek(base)
        f.write(boot)
        child = 3 if is32 else 2
        f.seek(root)
        f.write(entry(b"DOCS       ", 16, child))
        f.write(entry(b"\xe5EPORT  TXT", 32, 8, 900))
        f.seek(root + 512)
        f.write(entry(b".          ", 16, child))
        f.write(entry(b"..         ", 16, 0))
        f.write(entry(b"NOTES   TXT", 32, 7, 12))
        if cycle:
            f.write(bytes([229]) + bytes(31))
            f.write((bytes([229]) + bytes(31)) * 12)
            width = 4 if is32 else 2
            f.seek(base + reserved * 512 + child * width)
            f.write(child.to_bytes(width, "little"))
    return root


@pytest.mark.parametrize("is32", [False, True])
@pytest.mark.parametrize("partition", [False, True])
def test_directory(tmp_path, is32, partition):
    path = tmp_path / "fat.img"
    root = sample(path, is32, partition)
    d = image.inspect(path)
    part = 1 if partition else None
    result = fat.catalog(d, part, contains=".txt", limit=1)
    assert result["filesystem"] == ("FAT32" if is32 else "FAT16")
    assert result["truncated"] and result["matched"] == 2
    (record,) = fat.catalog(d, part, deleted=True)["files"]
    assert record["path"] == "/?EPORT.TXT" and record["entry_offset"] == root + 32
    assert fat.catalog(d, part, minimum=1000)["matched"] == 0
    assert (
        fat.catalog(d, part, contains="docs/")["files"][0]["path"] == "/DOCS/NOTES.TXT"
    )
    stop = Event()
    stop.set()
    with pytest.raises(CancelledError):
        fat.catalog(d, part, cancel=stop)


def test_fat_loop(tmp_path):
    path = tmp_path / "loop.img"
    sample(path, cycle=True)
    with pytest.raises(ValueError, match="循环"):
        fat.catalog(image.inspect(path))


def test_lfn():
    raw = bytearray(32)
    raw[0] = 65
    raw[11] = 15
    short = b"FOO     TXT"
    checksum = 0
    for b in short:
        checksum = ((checksum >> 1) + 128 * (checksum % 2) + b) % 256
    raw[13] = checksum
    data = "中文文件.txt".encode("utf-16le").ljust(26, b"\x00")
    raw[1:11], raw[14:26], raw[28:] = data[:10], data[10:22], data[22:]
    assert fat.long_name([raw], short) == "中文文件.txt"
    raw[13] ^= 1
    assert fat.long_name([raw], short) is None


def test_cli(tmp_path):
    path = tmp_path / "example.img"
    sample(path, partition=True)
    before = path.read_bytes()
    cli = [sys.executable, "-X", "utf8", "-m", "opendisk"]
    result = json.loads(
        subprocess.check_output(cli + ["files", str(path), "--part", "1", "--deleted"])
    )
    assert result["matched"] == 1
    result = json.loads(
        subprocess.check_output(cli + ["search", str(path), "55 AA", "--start", "511"])
    )
    assert result == {"found": True, "offset": 1022, "lba": 1, "within_sector": 510}
    assert path.read_bytes() == before
