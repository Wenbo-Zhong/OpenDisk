"""Only temporary ordinary RAW files. No inventory, device paths or mounts."""

from concurrent.futures import CancelledError
from dataclasses import asdict
from hashlib import sha256
import os
import struct
from threading import Event
import pytest

from opendisk import catalog, image
from opendisk.discovery import find_volumes
from opendisk.extents import file_extents
from opendisk.preview import preview
from test_ntfs import sample as ntfs
from test_exfat import sample as exfat
from test_fat import sample as fat
from test_fat_backend import formatted
from test_layouts import dual
from test_gpt_health import correct_header
from test_picture_interfaces import gallery
from opendisk.picture import check_image

BASE = 8192
SECOND = BASE + 65536


def fixture(path, raw, sector=512):
    path.write_bytes(raw)
    return image.inspect(path, sector)


def lost(path, sector=512):
    return fixture(path, bytes(BASE) + ntfs() + exfat() + bytes(512), sector)


def digest(p):
    return sha256(p.read_bytes()).digest()


@pytest.mark.parametrize("fs", ["FAT16", "FAT32", "exFAT", "NTFS"])
@pytest.mark.parametrize("sector", [512, 4096])
def test_discovery_offset(tmp_path, fs, sector):
    p = tmp_path / "候选.img"
    src = tmp_path / "卷.img"
    if fs.startswith("FAT"):
        fat(src, fs == "FAT32")
    else:
        src.write_bytes((ntfs if fs == "NTFS" else exfat)())
    original = catalog.catalog(image.inspect(src))
    disk = fixture(p, bytes(BASE) + src.read_bytes() + bytes(512), sector)
    before = digest(p)
    layout = asdict(disk)
    end = disk.size - 512
    events = []
    found = find_volumes(disk, BASE, end, progress=lambda *v: events.append(v))
    (row,) = found.report["candidates"]
    assert (
        row["filesystem"] == fs
        and row["offset"] == BASE
        and row["size"] == src.stat().st_size
    )
    assert row["structure_valid"] and row["range_valid"] and row["image_bounds_valid"]
    assert row["directory_readable"] and row["can_browse"] and not row["confirmed"]
    assert row["lba"] == BASE // sector and row["status"] == "browsable"
    view = found.volume(BASE)
    assert catalog.volume_bounds(view, None) == (BASE, end - BASE)
    for entry in original["files"]:
        entry["entry_offset"] += BASE
    assert catalog.catalog(view) == original
    with image.open_image(view) as f:
        with pytest.raises(ValueError):
            image.read_at(f, BASE - 1, 1)
        with pytest.raises(ValueError):
            image.read_at(f, end - 1, 2)
    assert events[0] == (0, end - BASE) and events[-1] == (end - BASE, end - BASE)
    assert asdict(disk) == layout and digest(p) == before


@pytest.mark.parametrize("typ", [16, 32])
def test_real_fat_chain(tmp_path, typ):
    src = tmp_path / "volume.img"
    _, n = formatted(src, typ)
    p = tmp_path / "combined.img"
    disk = fixture(p, bytes(BASE) + src.read_bytes())
    before = digest(p)
    found = find_volumes(disk, BASE, disk.size, max_bytes=1 << 20)
    row = found.report["candidates"][0]
    assert row["can_browse"], found.report
    view = found.volume(BASE)
    (item,) = catalog.catalog(view)["files"]
    assert preview(view, item["entry_offset"], length=4096)["text"] == "A" * n + "BBBB"
    assert file_extents(view, item["entry_offset"])["layout"] == "fragmented"
    assert before == digest(p)


@pytest.mark.parametrize(
    "case",
    [
        "truncated",
        "marker",
        "unknown",
        "fake",
        "mft",
        "root",
        "crc",
        "fat12",
        "range",
        "image",
        "fat",
    ],
)
def test_refuse_unverified(tmp_path, case):
    raw = ntfs()
    status = "invalid_structure"
    if case == "truncated":
        raw = raw[:180]
        status = "truncated"
    elif case == "marker":
        raw[511] ^= 1
    elif case == "unknown":
        raw[3:11] = b"UNKNOWN "
        status = "unconfirmed"
    elif case == "fake":
        raw[11:510] = bytes(499)
    elif case == "mft":
        raw[4 * 512] ^= 1
    elif case == "root":
        raw[14 * 512] ^= 1
        status = "unconfirmed"
    elif case == "crc":
        raw = exfat()
        raw[300] ^= 1
    elif case == "fat12":
        raw[3:11] = b"UNKNOWN "
        raw[54:62] = b"FAT12   "
        status = "unconfirmed"
    elif case == "range":
        status = "outside_range"
    elif case == "image":
        raw = raw[:-1]
        status = "outside_image"
    elif case == "fat":
        raw[3:11] = b"UNKNOWN "
        raw[82:90] = b"FAT32   "
    disk = fixture(tmp_path / "damaged.img", bytes(BASE) + raw)
    found = find_volumes(disk, BASE, disk.size - int(case == "range"))
    row = found.report["candidates"][0]
    assert row["status"] == status and row["reason"] and not row["can_browse"]
    assert not row["confirmed"]
    if case == "range":
        assert row["image_bounds_valid"] and not row["range_valid"]
    if case == "image":
        assert not row["image_bounds_valid"]
    with pytest.raises(ValueError):
        found.volume(BASE)


@pytest.mark.parametrize(
    "case", ["FAT32", "exFAT", "mutable", "bad_checksum", "different"]
)
def test_reserved_boot_copy(tmp_path, case):
    # Space beyond the end makes a shifted, spurious second volume fit.
    path = tmp_path / "padded.img"
    if case == "FAT32":
        original = tmp_path / "formatted.img"
        formatted(original, 32)
        raw = original.read_bytes()
        rel = 6 * 512
    else:
        from test_exfat import rotate_sum

        raw = exfat()
        rel = 12 * 512
        raw[rel : 2 * rel] = raw[:rel]
        if case == "mutable":
            raw[rel + 106] ^= 2
            raw[rel + 112] = 17
        elif case in ("bad_checksum", "different"):
            # Leave the first 512 bytes identical. Verify all 12 sectors.
            raw[rel + 700] ^= 1
            if case == "different":
                body = raw[rel : rel + 11 * 512]
                crc = rotate_sum(
                    [v for i, v in enumerate(body) if i not in (106, 107, 112)], 32
                )
                raw[rel + 11 * 512 : 2 * rel] = struct.pack("<I", crc) * 128
    disk = fixture(path, bytes(BASE) + raw + bytes(16384))
    before = digest(path)
    result = find_volumes(disk, BASE, disk.size, max_bytes=1 << 20)
    rows = {r["offset"]: r for r in result.report["candidates"]}
    main, copy = rows[BASE], rows[BASE + rel]
    assert not copy["can_browse"]
    if case == "different":
        assert main["status"] == copy["status"] == "conflict"
        assert copy["backup_of"] is None
    else:
        assert main["can_browse"] and catalog.catalog(result.volume(BASE))["matched"]
        if case == "bad_checksum":
            assert copy["status"] == "invalid_structure" and copy["backup_of"] is None
        else:
            assert copy["status"] == "backup" and copy["backup_of"] == BASE
    with pytest.raises(ValueError):
        result.volume(BASE + rel)
    assert digest(path) == before


def test_repeated_overlapping_and_touching(tmp_path):
    data = ntfs()
    both = data[:32768] + data
    path = tmp_path / "overlap.img"
    disk = fixture(path, bytes(BASE) + both)
    found = find_volumes(disk, 0, disk.size)
    a, b = found.report["candidates"]
    assert a["offset"] == BASE and b["same_boot_as"] == BASE
    assert a["candidate_overlaps"] == [b["offset"]]
    assert b["candidate_overlaps"] == [a["offset"]]
    for row in (a, b):
        assert row["status"] == "conflict" and not row["can_browse"]
        with pytest.raises(ValueError):
            found.volume(row["offset"])
    disk = fixture(path, bytes(BASE) + data + data)
    a, b = find_volumes(disk, 0, disk.size).report["candidates"]
    assert a["end"] == b["offset"] and a["can_browse"] and b["can_browse"]
    assert b["same_boot_as"] == a["offset"]


@pytest.mark.parametrize("exact", [True, False])
def test_partition_conflicts(tmp_path, exact):
    raw = bytearray(BASE) + ntfs()
    raw[510:512] = b"\x55\xaa"
    struct.pack_into("<B3xII", raw, 450, 7, BASE // 512, 128 if exact else 120)
    disk = fixture(tmp_path / "mbr.img", raw)
    info = asdict(disk)
    r = find_volumes(disk, 0, disk.size)
    (row,) = r.report["candidates"]
    assert row["status"] == ("existing" if exact else "conflict")
    assert row["structure_valid"] and not row["can_browse"]
    assert row["existing_part"] == 1 if exact else row["partition_overlaps"] == [1]
    with pytest.raises(ValueError):
        r.volume(BASE)
    assert asdict(disk) == info


@pytest.mark.parametrize("conflict", [True, False])
def test_gpt_preserved(tmp_path, conflict):
    n = 4096
    raw = dual(n)
    start = 70 * n
    raw[start : start + 65536] = ntfs()
    if conflict:
        raw[127 * n + 56] ^= 1
        correct_header(raw, n, 127)
    disk = fixture(tmp_path / "gpt.img", raw, n)
    old = asdict(disk)
    (row,) = find_volumes(disk, start, disk.size).report["candidates"]
    assert row["structure_valid"]
    if conflict:
        assert row["status"] == "conflict" and "GPT" in row["reason"]
    else:
        assert row["can_browse"]
    assert old == asdict(disk)


def test_hit_cap_and_resume(tmp_path):
    block = bytes(510) + b"\x55\xaa"
    d = fixture(tmp_path / "noise.img", block * 101 + ntfs())
    batch = find_volumes(d, 0, d.size).report
    assert batch["matched"] == 100 and batch["next_start"] == 51200
    assert batch["stop_reason"] == "hit_limit"
    tail = find_volumes(d, batch["next_start"], d.size).report
    assert tail["next_start"] is None
    assert [r["offset"] for r in batch["candidates"] + tail["candidates"]] == list(
        range(0, 102 * 512, 512)
    )


def test_physical_read_budget(tmp_path, monkeypatch):
    path = tmp_path / "limited.img"
    disk = lost(path)
    reads = []
    original = image.read_at

    def count(f, start, n):
        reads.append((start, n))
        return original(f, start, n)

    monkeypatch.setattr(image, "read_at", count)
    r = find_volumes(disk, BASE, disk.size, max_bytes=512).report
    assert r["next_start"] == BASE + 512 and r["stop_reason"] == "byte_budget"
    assert r["candidates"][0]["status"] == "probe_budget"
    assert reads == [(BASE, 512)] and r["bytes_read"] == 512
    reads.clear()
    r = find_volumes(disk, BASE, disk.size, max_bytes=65536).report
    assert r["next_start"] == SECOND and r["bytes_read"] == 65536
    assert sum(n for s, n in reads) == 65536 and r["candidates"][0]["can_browse"]
    reads.clear()
    tail = find_volumes(disk, SECOND, disk.size - 512).report
    assert tail["candidates"][0]["filesystem"] == "exFAT"
    assert all(SECOND <= s < s + n <= disk.size - 512 for s, n in reads)


def test_misaligned_noise(tmp_path):
    d = fixture(tmp_path / "noise.img", bytes(513) + ntfs())
    assert not find_volumes(d, 0, d.size).report["matched"]


@pytest.mark.parametrize(
    "start,end,budget",
    [
        (1, 512, 512),
        (0, 0, 512),
        (-1, 1, 512),
        (1024, 512, 512),
        (0, 2**30, 512),
        (0, 1024, 0),
        (0, 1024, 513),
        (0, 1024, 64 * 1024**2 + 512),
    ],
)
def test_bad_bounds(tmp_path, start, end, budget):
    d = lost(tmp_path / "range.img")
    with pytest.raises(ValueError):
        find_volumes(d, start, end, max_bytes=budget)


@pytest.mark.parametrize("early", [True, False])
def test_cancel(tmp_path, early):
    p = tmp_path / "cancel.img"
    d = lost(p)
    before = digest(p)
    stop = Event()
    events = []
    if early:
        stop.set()

    def progress(n, total):
        events.append(n)
        if n:
            stop.set()

    with pytest.raises(CancelledError):
        find_volumes(d, 0, d.size, cancel=stop, progress=progress)
    assert not events if early else events == [0, 65536]
    assert digest(p) == before


def test_stale_header_and_source(tmp_path):
    p = tmp_path / "stale.img"
    disk = lost(p)
    result = find_volumes(disk, BASE, disk.size)
    view = result.volume(BASE)
    stamp = p.stat()
    with p.open("r+b") as f:
        f.seek(BASE + 111)
        f.write(b"x")
    os.utime(p, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    with pytest.raises(ValueError, match="变化"):
        result.volume(BASE)
    with pytest.raises(ValueError, match="变化"):
        catalog.catalog(view)
    p.write_bytes(bytes(4096))
    with pytest.raises(ValueError, match="变化"):
        result.volume(SECOND)


def test_deleted_and_image_check(tmp_path):
    disk = lost(tmp_path / "deleted.img")
    batch = find_volumes(disk, BASE, disk.size)
    vol = batch.volume(SECOND)
    (row,) = catalog.catalog(vol, deleted=True)["files"]
    assert row["entry_offset"] == SECOND + 26 * 512
    with pytest.raises(ValueError):
        preview(vol, row["entry_offset"])
    src = tmp_path / "photos.img"
    gallery(src)
    disk = fixture(tmp_path / "photos-raw.img", bytes(BASE) + src.read_bytes())
    vol = find_volumes(disk, BASE, disk.size).volume(BASE)
    assert check_image(vol, BASE + 25 * 512)["status"] == "decoded"
