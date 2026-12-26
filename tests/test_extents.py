"""Physical mappings checked against synthetic bytes, not inferred from preview text."""

from concurrent.futures import CancelledError
from contextlib import closing
from threading import Event
import os
import struct

import pytest

from opendisk import catalog, image, index_file
from opendisk.extents import file_extents
from opendisk.preview import preview
from test_ads import ENTRY, sample as ads, named
from test_deleted_preview import deleted_exfat, deleted_ntfs
from test_exfat import rotate_sum
from test_fat import sample as fat
from test_fat_backend import formatted
from test_ntfs import file, resident, sample as ntfs
from test_preview import fragmented_exfat, fragmented_ntfs


def fixture(tmp_path, raw, sector=512):
    path = tmp_path / "layout.img"
    path.write_bytes(raw)
    return image.inspect(path, sector)


def reconstruct(raw, report):
    parts = []
    pos = 0
    for seg in report["extents"]:
        n = seg["length"]
        addr = seg["image_offset"]
        assert seg["file_offset"] == pos and n > 0
        if seg["kind"] == "logical_zero":
            assert addr is None and seg["lba"] is None and not seg["can_jump"]
            parts.append(bytes(n))
        else:
            assert seg["can_jump"]
            assert seg["lba"] * report["sector_size"] + seg["within_sector"] == addr
            parts.append(raw[addr : addr + n])
        pos += n
    assert pos == report["size"]
    return b"".join(parts)


@pytest.mark.parametrize("sector", [512, 4096])
def test_resident_split_and_fixup(tmp_path, sector):
    raw = ntfs()
    value = bytes(range(250)) * 2
    record = file(17, "split.txt", extra=resident(128, value))
    # Place the displaced original bytes in the update sequence array.
    start = 56 + len(resident(0x30, bytes(66 + len("split.txt") * 2))) + 24
    record[50:52] = value[510 - start : 512 - start]
    raw[38 * 512 : 39 * 512] = record[:512]
    raw[50 * 512 : 51 * 512] = record[512:]
    disk = fixture(tmp_path, raw, sector)
    r = file_extents(disk, 38 * 512, file_offset=512 - start)
    assert r["location"]["image_offset"] == 50 * 512
    assert r["location"]["lba"] == 50 * 512 // sector
    result = file_extents(disk, 38 * 512)
    assert result["layout"] == "resident" and result["physical_runs"] == 0
    assert result["allocation"]["status"] == "resident"
    assert [e["kind"] for e in result["extents"]] == ["resident", "fixup", "resident"]
    assert result["extents"][1]["image_offset"] == 38 * 512 + 50
    assert (
        reconstruct(raw, result)
        == value
        == bytes.fromhex(preview(disk, 38 * 512, length=512)["hex"])
    )


@pytest.mark.parametrize(
    "make,offset,lbas",
    [(fragmented_ntfs, ENTRY, (80, 90)), (fragmented_exfat, 26 * 512, (31, 35))],
)
@pytest.mark.parametrize("sector", [512, 4096])
def test_fragmented_zero_paging(tmp_path, make, offset, lbas, sector):
    raw = make()
    disk = fixture(tmp_path, raw, sector)
    result = file_extents(disk, offset)
    assert result["layout"] == "fragmented" and result["physical_runs"] == 2
    assert result["allocation"]["status"] == "unknown"
    assert [e["image_offset"] for e in result["extents"]] == [
        lbas[0] * 512,
        lbas[1] * 512,
        None,
    ]
    assert reconstruct(raw, result) == b"a" * 512 + b"b" * 3 + bytes(5)
    for i in range(3):
        page = file_extents(disk, offset, skip=i, limit=1)
        assert page["extents"] == result["extents"][i : i + 1]
        assert page["next_skip"] == (i + 1 if i < 2 else None)
    for i in [0, 511, 512, 514, 515, 519]:
        loc = file_extents(disk, offset, file_offset=i, limit=1)["location"]
        expected = lbas[i // 512] * 512 + i % 512 if i < 515 else None
        assert loc["image_offset"] == expected
        assert loc["can_jump"] == (i < 515)
    assert disk.path.read_bytes() == raw


@pytest.mark.parametrize("make", [deleted_ntfs, deleted_exfat])
@pytest.mark.parametrize("status", ["unknown", "free", "conflict"])
def test_deleted_entire_file(tmp_path, make, status):
    raw, offset = make(status)
    disk = fixture(tmp_path, raw)
    result = file_extents(disk, offset, limit=1, file_offset=0)
    assert result["allocation"]["status"] == status
    assert result["location"]["can_jump"] == (status == "free")
    assert result["extents"][0]["can_jump"] == (status == "free")
    assert "空闲不代表" in result["note"]
    if make == deleted_exfat:
        assert result["layout"] == "contiguous"
        if status == "conflict":
            assert result["extents"][0]["allocation"] == "mixed"
    if status != "free":
        assert result["location"]["image_offset"] is None
        with pytest.raises(ValueError):
            preview(disk, offset, length=1)


@pytest.mark.parametrize("is32", [False, True])
@pytest.mark.parametrize("occupied", [True, False])
def test_deleted_fat(tmp_path, is32, occupied):
    path = tmp_path / "fat.img"
    root = fat(path, is32, partition=True)
    disk = image.inspect(path)
    if occupied:
        with path.open("r+b") as f:
            r = catalog.volume_reader(f, disk, 1, None)
            f.seek(r.table + 8 * r.width)
            f.write(bytes([255]) * r.width)
        disk = image.inspect(path)
    r = file_extents(disk, root + 32, 1)
    assert r["layout"] == "unknown" and r["partial"] and r["physical_runs"] is None
    assert r["allocation"]["status"] == ("conflict" if occupied else "partial")
    assert r["allocation"]["checked_clusters"] == 1
    first, rest = r["extents"]
    assert first["length"] == 512 and first["can_jump"] != occupied
    assert rest["length"] == 388 and rest["kind"] == "unknown"
    assert rest["image_offset"] is None
    assert file_extents(disk, root + 32, 1, file_offset=512)["location"]["lba"] is None


@pytest.mark.parametrize("typ", [16, 32])
def test_tsk_runs(tmp_path, typ):
    disk, cluster = formatted(tmp_path / "fat.img", typ)
    row = catalog.catalog(disk)["files"][0]
    result = file_extents(disk, row["entry_offset"])
    assert result["engine"] == "pytsk3"
    assert result["layout"] == "fragmented"
    assert result["allocation"]["status"] == "allocated"
    assert result["extents"][1]["length"] == 4
    assert reconstruct(disk.path.read_bytes(), result) == b"A" * cluster + b"BBBB"
    with disk.path.open("r+b") as f:
        r = catalog.volume_reader(f, disk, None, None)
        f.seek(r.table + 9 * r.width)
        f.write((5).to_bytes(r.width, "little"))
    with pytest.raises(ValueError):
        file_extents(image.inspect(disk.path), row["entry_offset"])


def test_exfat_deleted_lost_chain(tmp_path):
    raw, offset = deleted_exfat("free")
    group = raw[offset : offset + 96]
    for i in (0, 32, 64):
        group[i] |= 128
    group[33] = 1
    struct.pack_into("<H", group, 2, rotate_sum(group[:2] + group[4:], 16))
    for i in (0, 32, 64):
        group[i] &= 127
    raw[offset : offset + 96] = group
    r = file_extents(fixture(tmp_path, raw), offset)
    assert r["layout"] == "unknown" and r["allocation"]["checked_clusters"] == 0
    assert r["extents"][0]["image_offset"] is None


@pytest.mark.parametrize("last", [0, 8, 200, 0xFFFFFFF7])
def test_invalid_exfat_chain(tmp_path, last):
    raw = fragmented_exfat()
    struct.pack_into("<I", raw, 24 * 512 + 12 * 4, last)
    with pytest.raises(ValueError):
        file_extents(fixture(tmp_path, raw), 26 * 512)


@pytest.mark.parametrize(
    "mode", ["overlap", "outside", "mft", "short", "bad_valid", "flags"]
)
def test_invalid_ntfs(tmp_path, mode):
    raw = fragmented_ntfs()
    pos = raw.index(bytes([17, 1, 80, 17, 1, 10, 0]))
    if mode == "overlap":
        raw[pos + 5] = 0
    if mode == "outside":
        raw[pos + 5] = 90
    if mode == "mft":
        raw[pos + 2] = 5
    if mode == "short":
        struct.pack_into("<Q", raw, pos - 16, 1025)
    if mode == "bad_valid":
        struct.pack_into("<Q", raw, pos - 8, 521)
    if mode == "flags":
        raw[pos - 52] = 1
    with pytest.raises(ValueError):
        file_extents(fixture(tmp_path, raw), ENTRY)


def test_merge_adjacent_and_clip(tmp_path):
    raw = fragmented_ntfs()
    pos = raw.index(bytes([17, 1, 80, 17, 1, 10, 0]))
    raw[pos + 5] = 1
    result = file_extents(fixture(tmp_path, raw), ENTRY)
    assert result["layout"] == "contiguous" and result["physical_runs"] == 1
    assert [s["length"] for s in result["extents"]] == [515, 5]


@pytest.mark.parametrize("allocated", [True, False])
def test_live_bitmap_and_tail(tmp_path, allocated):
    raw = fragmented_ntfs()
    bits = bytearray([255] * 16)
    if not allocated:
        bits[11] &= ~4
    raw[16 * 512 : 18 * 512] = file(6, "$Bitmap", extra=resident(128, bits))
    result = file_extents(fixture(tmp_path, raw), ENTRY)
    assert result["allocation"]["status"] == ("allocated" if allocated else "conflict")
    assert result["jumpable_bytes"] == (515 if allocated else 0)
    assert result["logical_zero_bytes"] == 5
    assert result["extents"][0]["allocation"] == "allocated"
    assert result["extents"][1]["allocation"] == ("allocated" if allocated else "free")


def test_zero_only_tail_still_checks_final_cluster(tmp_path):
    raw, offset = deleted_exfat("conflict")
    group = raw[offset : offset + 96]
    for i in (0, 32, 64):
        group[i] |= 128
    struct.pack_into("<Q", group, 40, 512)
    struct.pack_into("<H", group, 2, rotate_sum(group[:2] + group[4:], 16))
    for i in (0, 32, 64):
        group[i] &= 127
    raw[offset : offset + 96] = group
    result = file_extents(fixture(tmp_path, raw), offset)
    assert result["allocation"]["status"] == "conflict"
    assert result["logical_zero_bytes"] == 8 and result["jumpable_bytes"] == 0
    assert result["extents"][0]["allocation"] == "free"
    assert result["extents"][0]["image_offset"] is None


@pytest.mark.parametrize("status", ["free", "conflict", "unknown"])
def test_stream_independence(tmp_path, status):
    raw = ads(status)
    disk = fixture(tmp_path, raw)
    default = file_extents(disk, ENTRY)
    a, b = catalog.list_streams(disk, ENTRY)["streams"]
    assert reconstruct(raw, default) == b"public"
    assert reconstruct(
        raw, file_extents(disk, ENTRY, stream_id=a["stream_id"])
    ).startswith(b"[Zone")
    frag = file_extents(disk, ENTRY, stream_id=b["stream_id"])
    assert frag["stream_name"] == "图层🌊"
    assert frag["allocation"]["status"] == status
    assert all(not s["can_jump"] for s in frag["extents"]) == (status != "free")


def test_empty_unknown_cancel_bounds(tmp_path):
    d = fixture(tmp_path, ads(extras=[named("empty", b""), named("bad", flags=1)]))
    a, b = catalog.list_streams(d, ENTRY)["streams"]
    result = file_extents(d, ENTRY, stream_id=a["stream_id"], file_offset=0)
    assert (
        result["layout"] == "empty"
        and not result["extents"]
        and result["location"] is None
    )
    for bad in [
        dict(skip=-1),
        dict(limit=101),
        dict(limit=0),
        dict(file_offset=6),
        dict(skip=2, file_offset=1),
        dict(file_offset=-1),
        dict(stream_id=1),
        dict(stream_id=b["stream_id"]),
    ]:
        with pytest.raises(ValueError):
            file_extents(d, ENTRY, **bad)
    for record in (ENTRY + 1, 36 * 512, -1):
        with pytest.raises(ValueError):
            file_extents(d, record)
    stop = Event()
    stop.set()
    with pytest.raises(CancelledError):
        file_extents(d, ENTRY, cancel=stop)


def test_bound_index(tmp_path):
    d = fixture(tmp_path, ads())
    idx = tmp_path / "test.odix"
    with closing(catalog.scan(d)) as scan:
        index_file.save(scan, d, None, idx)
    with closing(index_file.load(d, None, idx)) as loaded:
        assert file_extents(d, ENTRY, scan=loaded)["layout"] == "resident"
        with pytest.raises(ValueError):
            file_extents(d, ENTRY + 1, scan=loaded)
        with pytest.raises(ValueError):
            file_extents(image.inspect(d.path, 4096), ENTRY, scan=loaded)
        stat = d.path.stat()
        with d.path.open("r+b") as f:
            f.seek(ENTRY + 56 + 24 + 66)
            f.write("S".encode("utf-16le"))
        os.utime(d.path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        with pytest.raises(ValueError, match="不一致"):
            file_extents(d, ENTRY, scan=loaded)
    with pytest.raises(ValueError, match="指纹"):
        index_file.load(d, None, idx)
