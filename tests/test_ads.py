"""Synthetic named NTFS streams. No host filesystem streams or device paths."""

from concurrent.futures import CancelledError
from io import BytesIO
import struct
from threading import Event
from types import SimpleNamespace

import pytest
from dissect.ntfs.mft import MftRecord

from opendisk import image
from opendisk.allocation import assess
from opendisk.catalog import catalog, list_streams
from opendisk.preview import MAX_FILE_OFFSET, preview
from test_deleted_preview import deleted_ntfs
from test_ntfs import file, resident
from test_preview import fragmented_exfat

ENTRY = 51 * 512
ZONE = b"[ZoneTransfer]\r\nZoneId=3"
MAIN = b"public"


def named(name, data=None, *, flags=0):
    """An ordinary resident stream, or a fragmented stream with a zero tail."""
    encoded = name.encode("utf-16le")
    header = 24 if data is not None else 64
    start = (header + len(encoded) + 7) & ~7
    payload = data if data is not None else bytes([17, 1, 80, 17, 1, 10, 0])
    buf = bytearray((start + len(payload) + 7) & ~7)
    struct.pack_into(
        "<IIBBHH",
        buf,
        0,
        128,
        len(buf),
        int(data is None),
        len(encoded) // 2,
        header,
        flags,
    )
    if data is None:
        struct.pack_into("<QH", buf, 24, 1, start)
        struct.pack_into("<QQQ", buf, 40, 1024, 520, 515)
    else:
        struct.pack_into("<IH", buf, 16, len(data), start)
    buf[header : header + len(encoded)] = encoded
    buf[start : start + len(payload)] = payload
    return buf


def sample(status="active", extras=None, *, primary=True):
    raw, offset = deleted_ntfs(status)
    assert offset == ENTRY
    if extras is None:
        extras = [named("Zone.Identifier", ZONE), named("图层🌊")]
    attrs = resident(128, MAIN) if primary else bytearray()
    for i, extra in enumerate(extras, 2):
        struct.pack_into("<H", extra, 14, i)
        attrs.extend(extra)
    record = file(18, "sample.bin", flags=int(status == "active"), extra=attrs)
    assert len(record) == 1024
    if len(attrs) > 320:
        # Reconstruct displaced bytes from the synthetic attribute area.
        pos = 56 + len(resident(0x30, bytes(66 + 2 * len("sample.bin"))))
        record[50:52] = bytes(attrs + b"\xff" * 4).ljust(1024, b"\0")[
            510 - pos : 512 - pos
        ]
    raw[offset : offset + 1024] = record
    return raw


def write_disk(tmp_path, raw):
    path = tmp_path / "备用流.img"
    path.write_bytes(raw)
    return image.inspect(path)


def test_compare_dissect(tmp_path):
    raw = sample()
    disk = write_disk(tmp_path, raw)
    volume = SimpleNamespace(fh=BytesIO(raw), cluster_size=512, mft=None)
    mft = MftRecord.from_bytes(bytes(raw[ENTRY : ENTRY + 1024]), ntfs=volume)
    rows = list_streams(disk, ENTRY)["streams"]
    assert [r["name"] for r in rows] == [a.name for a in mft.attributes.DATA if a.name]
    assert [r["resident"] for r in rows] == [True, False]
    for row in rows:
        name = row["name"]
        assert row["size"] == mft.size(name)
        reference = mft.open(name).read()
        out = preview(disk, ENTRY, length=4096, stream_id=row["stream_id"])
        assert out["stream_name"] == name
        valid = len(ZONE) if row["resident"] else 515
        # OpenDisk explicitly masks uninitialized bytes beyond ValidDataLength.
        assert bytes.fromhex(out["hex"]) == reference[:valid].ljust(row["size"], b"\0")
    assert catalog(disk, contains="sample.bin")["files"][0]["size"] == len(MAIN)
    main = preview(disk, ENTRY)
    assert "stream_id" not in main and main["text"] == MAIN.decode()
    assert disk.path.read_bytes() == raw


@pytest.mark.parametrize("status", ["free", "conflict", "unknown"])
def test_deleted_independent_allocation(tmp_path, status):
    disk = write_disk(tmp_path, sample(status))
    zone, big = list_streams(disk, ENTRY)["streams"]
    assert assess(disk, ENTRY)["status"] == "resident"
    assert assess(disk, ENTRY, stream_id=zone["stream_id"])["status"] == "resident"
    assert preview(disk, ENTRY, stream_id=zone["stream_id"])["text"] == ZONE.decode()
    key = big["stream_id"]
    report = assess(disk, ENTRY, stream_id=key)
    assert report["status"] == status and report["stream_name"] == big["name"]
    if status == "free":
        page = preview(disk, ENTRY, stream_id=key, file_offset=510, length=7)
        assert bytes.fromhex(page["hex"]) == b"aabbb\0\0"
        assert page["next_offset"] == 517 and "候选" in page["note"]
    else:
        for offset in [0, 515]:
            with pytest.raises(ValueError, match="分配位图"):
                preview(disk, ENTRY, stream_id=key, file_offset=offset, length=1)


@pytest.mark.parametrize(
    "bad", ["before", "overrun", "overlap", "unpaired", "control", "run_overlap"]
)
def test_malformed_name_does_not_read_neighbors(tmp_path, bad):
    a = named("secret", None if bad == "run_overlap" else b"hidden")
    if bad == "before":
        struct.pack_into("<H", a, 10, 2)
    if bad == "overrun":
        a[9] = 255
    if bad == "overlap":
        struct.pack_into("<H", a, 20, 26)
    if bad == "unpaired":
        a[24:26] = b"\0\xd8"
    if bad == "control":
        a[24:26] = b"\n\0"
    if bad == "run_overlap":
        struct.pack_into("<H", a, 32, 64)
    disk = write_disk(tmp_path, sample(extras=[a, named("ok", b"ok")]))
    result = list_streams(disk, ENTRY)
    assert result["invalid"] == 1 and result["partial"]
    (ok,) = result["streams"]
    assert ok["name"] == "ok"
    with pytest.raises(ValueError):
        preview(disk, ENTRY, stream_id=ok["stream_id"] - len(a))
    assert preview(disk, ENTRY)["text"] == "public"


def test_page_and_selector_scope(tmp_path):
    raw = sample(
        extras=[named("same", b"1"), named("same", b"2"), named("empty", b"")],
        primary=False,
    )
    disk = write_disk(tmp_path, raw)
    first = list_streams(disk, ENTRY, limit=1)
    assert first["matched"] == 3 and first["next_skip"] == 1
    rest = list_streams(disk, ENTRY, skip=first["next_skip"])
    assert rest["next_skip"] is None
    rows = first["streams"] + rest["streams"]
    assert [preview(disk, ENTRY, stream_id=r["stream_id"])["text"] for r in rows] == [
        "1",
        "2",
        "",
    ]
    with pytest.raises(ValueError, match="未命名"):
        preview(disk, ENTRY)
    for entry, key in [
        (ENTRY, 56),
        (ENTRY, rows[0]["stream_id"] + 1),
        (38 * 512, rows[0]["stream_id"]),
    ]:
        for fn in [preview, assess]:
            with pytest.raises(ValueError, match="备用数据流"):
                fn(disk, entry, stream_id=key)
    for args in [dict(limit=0), dict(limit=101), dict(skip=-1), dict(skip=65536)]:
        with pytest.raises(ValueError):
            list_streams(disk, ENTRY, **args)
    for args in [
        dict(file_offset=MAX_FILE_OFFSET + 1),
        dict(file_offset=1),
        dict(length=4097),
    ]:
        with pytest.raises(ValueError):
            preview(disk, ENTRY, stream_id=rows[0]["stream_id"], **args)
    stop = Event()
    stop.set()
    with pytest.raises(CancelledError):
        list_streams(disk, ENTRY, cancel=stop)
    with pytest.raises(ValueError, match="普通文件"):
        list_streams(disk, 36 * 512)
    disk.path.write_bytes(b"changed")
    with pytest.raises(ValueError, match="变化"):
        list_streams(disk, ENTRY)


def test_non_ntfs_rejected(tmp_path):
    disk = write_disk(tmp_path, fragmented_exfat())
    with pytest.raises(ValueError, match="NTFS"):
        list_streams(disk, 26 * 512)
    for fn in [preview, assess]:
        with pytest.raises(ValueError, match="NTFS"):
            fn(disk, 26 * 512, stream_id=64)


@pytest.mark.parametrize("problem", ["flags", "short", "overlap", "continuation"])
def test_damaged_or_unsupported_runs(tmp_path, problem):
    a = named("frag")
    if problem == "flags":
        struct.pack_into("<H", a, 12, 0x8000)
    if problem == "short":
        struct.pack_into("<Q", a, 48, 1025)
    if problem == "overlap":
        a[-3] = 0
    if problem == "continuation":
        struct.pack_into("<Q", a, 16, 1)
    disk = write_disk(tmp_path, sample(extras=[a]))
    result = list_streams(disk, ENTRY)
    if problem == "continuation":
        assert result["partial"] and not result["matched"]
        return
    (item,) = result["streams"]
    assert item["reason"]
    for fn in [preview, assess]:
        with pytest.raises(ValueError):
            fn(disk, ENTRY, stream_id=item["stream_id"])
