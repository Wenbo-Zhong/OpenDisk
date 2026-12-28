"""Disposable ordinary RAW files only. Never mount or enumerate devices."""

from concurrent.futures import CancelledError
from dataclasses import replace
from hashlib import sha256
import os
from pathlib import Path
import struct
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
from uuid import UUID

from pyfatfs.PyFat import PyFat
import pytest
import pytsk3

from opendisk import discovery, fat, fat_format as fmt, gpt_edit, gpt_init, image, tsk
from test_gpt_repair import WINDOWS

MIB = 1 << 20
SLOT = 8
GUID = "a1fa3200-bb14-40bf-a40b-fbd03274a185"


@pytest.fixture
def scratch(tmp_path):
    with TemporaryDirectory(dir=tmp_path) as folder:
        yield Path(folder)


def prepared(folder, n=512, kind="basic", *, length=None, populated=True, attrs=0):
    """Partition at 1 MiB, then a neighbor in slot 1, with no giant bytearray."""
    if length is None:
        length = (40 if n == 512 else 272) * MIB
    size = length + 3*MIB
    layout = gpt_init._empty_gpt(SimpleNamespace(sector=n, size=size), b"test")
    table = bytearray(16384)
    end = MIB + length
    for slot, guid, typ, start, stop in (
        (SLOT, GUID, kind, MIB, end),
        (1, str(UUID(int=1)), "basic", end, end + MIB),
    ):
        struct.pack_into(
            "<16s16sQQQ", table, 128*(slot-1), UUID(gpt_edit.TYPES[typ]).bytes_le,
            UUID(guid).bytes_le, start//n, stop//n-1, attrs if slot == SLOT else 0,
        )
    layout = gpt_edit._rebuild(layout, bytes(table))
    path = folder / "临时 分区.img"
    with path.open("xb") as f:
        f.write(layout.mbr + layout.primary)
        f.seek(MIB - n)
        f.write(b"X" * n)
        if populated:
            f.write(b"P" * (2*MIB))
            f.seek(end - n)
            f.write(b"Z" * n)
        f.seek(end)
        f.write(b"Q" * MIB)
        f.seek(size - len(layout.backup))
        f.write(layout.backup)
    return image.raw_source(path, n)


def digest(path, offset=0):
    value = sha256()
    with path.open("rb") as f:
        f.seek(offset)
        for block in iter(lambda: f.read(MIB), b""):
            value.update(block)
    return value.digest()


def check_readers(path, report):
    n, length = report["sector"], report["length"]
    pf = PyFat(offset=MIB)
    pf.open(path, read_only=True)
    try:
        assert pf.fat_type == PyFat.FAT_TYPE_FAT32
        assert pf.bytes_per_cluster == report["cluster_size"]
        dirs, files, specials = pf.root_dir.get_entries()
        assert not dirs and not files
        assert len(specials) == bool(report["label"]) and all(x.is_volume_id() for x in specials)
    finally:
        pf.close()
    with path.open("rb") as f:
        reader = fat.Reader(f, MIB, length, None)
        assert reader.filesystem == "FAT32" and not list(reader.records())
        assert reader.count == report["cluster_count"] and reader.bps == n
        img = tsk.VolumeImage(reader)
        fs = pytsk3.FS_Info(img, type=pytsk3.TSK_FS_TYPE_FAT32)
        assert fs.info.block_size == n and fs.info.block_count == length // n
        assert fs.open_dir(path="/") is not None


@WINDOWS
@pytest.mark.parametrize("n, kind, label, populated", [
    (512, "basic", "a b-123_xyz", True),
    (4096, "esp", "", False),
])
def test_format_and_read(scratch, n, kind, label, populated):
    disk = prepared(scratch, n, kind, populated=populated)
    before = digest(disk.path)
    calls = []
    plan = fmt.preflight(disk, SLOT, GUID.upper(), label, progress=lambda a, b: calls.append((a, b)))
    assert plan == fmt.preflight(image.inspect(disk.path), SLOT, GUID, label.upper())
    assert (plan["status"], plan["metadata_checked"], plan["filesystem"]) == ("ready", True, "FAT32")
    assert (plan["slot"], plan["partition_guid"], plan["kind"]) == (SLOT, GUID, kind)
    assert (plan["start"], plan["length"]) == (MIB, disk.size - 3*MIB)
    assert plan["label"] == label.upper()
    prefix, table, cluster = plan["write_bytes"], plan["fat_bytes"], plan["cluster_size"]
    assert prefix == 32*n + 2*table + cluster
    assert (plan["backup_offset"], plan["backup_bytes"]) == (MIB, prefix)
    assert plan["writes"] == [
        dict(region="fat1", offset=MIB+32*n, length=table),
        dict(region="fat2", offset=MIB+32*n+table, length=table),
        dict(region="root", offset=MIB+32*n+2*table, length=cluster),
        dict(region="reserved", offset=MIB+n, length=31*n),
        dict(region="boot", offset=MIB, length=n),
    ]
    total = disk.size - (3*n + 32768)
    assert (prefix, total) in calls and calls[-1] == (total, total) and calls == sorted(calls)
    backup = Path(plan["backup_path"])
    assert backup.parent == scratch and backup.suffix == ".bak"
    assert list(scratch.iterdir()) == [disk.path] and digest(disk.path) == before
    with disk.path.open("rb") as f:
        first = f.read(MIB)
        old = f.read(prefix)
    tail = digest(disk.path, MIB + prefix)
    events = []
    result = fmt.execute(
        image.inspect(disk.path), SLOT, GUID, label, plan["confirmation"],
        progress=lambda a, b: events.append((a, b)), committing=lambda: events.append("commit"),
    )
    assert events == calls + ["commit"]
    assert result["status"] == "saved" and result["verified"] and "confirmation" not in result
    assert result["backup_path"] == str(backup) and result["writes"] == plan["writes"]
    assert backup.read_bytes() == old and result["backup_sha256"] == sha256(old).hexdigest()
    assert set(scratch.iterdir()) == {disk.path, backup}
    assert digest(disk.path, MIB + prefix) == tail
    with disk.path.open("rb") as f:
        assert f.read(MIB) == first
        data = f.read(prefix)
    assert data[:3*n] == data[6*n:9*n]
    assert data[0:3] == b"\xeb\x58\x90" and data[90:92] == b"\xcd\x18"
    assert data[510:512] == data[2*n+510:2*n+512] == b"\x55\xaa"
    assert discovery.boot_signature(data[:512]) == "FAT"
    assert discovery.boot_geometry("FAT", data[:512]) == (n, plan["length"] // n)
    assert struct.unpack_from("<HBHBHHBH", data, 11) == (n, cluster//n, 32, 2, 0, 0, 248, 0)
    assert struct.unpack_from("<IIIHHIHH", data, 28) == (
        MIB//n, plan["length"]//n, table//n, 0, 0, 2, 1, 6,
    )
    assert struct.unpack_from("<I", data, 67)[0]
    assert data[71:82] == (label.upper() or "NO NAME").encode().ljust(11)
    assert data[82:90] == b"FAT32   "
    count = (plan["length"] - 32*n - 2*table)//cluster
    assert count == plan["cluster_count"] and count >= 65525
    assert struct.unpack_from("<I480xIII12xI", data, n) == (
        0x41615252, 0x61417272, count - 1, 3, 0xAA550000,
    )
    assert data[32*n:32*n+table] == data[32*n+table:-cluster]
    assert struct.unpack_from("<III", data, 32*n) == (0x0FFFFFF8, 0x0FFFFFFF, 0x0FFFFFFF)
    assert data[32*n+12:32*n+table] == bytes(table - 12)
    root = data[71:82] + b"\x08" if label else b""
    assert data[-cluster:] == root.ljust(cluster, b"\0")
    check_readers(disk.path, result)


@WINDOWS
def test_reformat_populated_fat32(scratch):
    # Just over the cluster-size transition, with a partial cluster at the end.
    length = 262*MIB + 512
    disk = prepared(scratch, length=length, populated=False)
    plan = fmt.preflight(disk, SLOT, GUID)
    assert plan["cluster_size"] == 4096
    fmt.execute(disk, SLOT, GUID, "", plan["confirmation"])
    # Create a small existing file in cluster 3, immediately beyond the prefix.
    prefix = plan["write_bytes"]
    with disk.path.open("r+b") as f:
        for sector in (1, 7):
            f.seek(MIB + sector*512 + 488)
            f.write(struct.pack("<II", plan["cluster_count"]-2, 4))
        for i in range(2):
            f.seek(MIB + 32*512 + i*plan["fat_bytes"] + 12)
            f.write(struct.pack("<I", 0x0FFFFFFF))
        f.seek(MIB + prefix - 4096)
        f.write(struct.pack("<11sB14xHI", b"OLD     TXT", 32, 3, 4))
        f.seek(MIB + prefix)
        f.write(b"keep")
        f.seek(MIB + length - 4)
        f.write(b"tail")
    with disk.path.open("rb") as f:
        assert [r[0] for r in fat.Reader(f, MIB, length, None).records()] == ["/OLD.TXT"]
        old = image.read_at(f, MIB, prefix)
    disk = image.inspect(disk.path)
    with pytest.raises(ValueError):
        fmt.execute(disk, SLOT, GUID, "", plan["confirmation"])
    new = fmt.preflight(disk, SLOT, GUID, "new")
    result = fmt.execute(disk, SLOT, GUID, "new", new["confirmation"])
    assert Path(result["backup_path"]).read_bytes() == old
    assert Path(plan["backup_path"]).read_bytes() == bytes(prefix)
    with disk.path.open("rb") as f:
        assert image.read_at(f, MIB + prefix, 4) == b"keep"
        assert image.read_at(f, MIB + length - 4, 4) == b"tail"
    check_readers(disk.path, result)


@pytest.mark.parametrize("n, minimum", [(512, 66581), (4096, 65685)])
def test_geometry_boundaries(n, minimum):
    for length in ((minimum - 1) * n, fmt.MAX_BYTES + n):
        with pytest.raises(ValueError):
            fmt._geometry(length, n)
    assert fmt._geometry(minimum*n, n)[1] == 65525
    for cap, expected in ((260, 512), (8192, 4096), (16384, 8192), (32768, 16384), (65536, 32768)):
        for delta in (-n, 0, n):
            length = cap*MIB + delta
            if length > fmt.MAX_BYTES:
                continue
            cluster, count, table = fmt._geometry(length, n)
            if delta <= 0:
                assert cluster == max(expected, n)
            assert 65525 <= count == (length - 32*n - 2*table)//cluster
            assert table % n == 0 and table >= 4*(count + 2)
            assert table - n < 4*((length - 32*n - 2*(table-n))//cluster + 2)
            assert 32*n + 2*table + cluster < 17*MIB


def test_hidden_sector_overflow_without_large_image():
    start = 1 << 32
    layout = gpt_init._empty_gpt(SimpleNamespace(sector=512, size=(start+100000)*512), b"test")
    table = bytearray(16384)
    struct.pack_into(
        "<16s16sQQ", table, 128*(SLOT-1), UUID(gpt_edit.TYPES["basic"]).bytes_le,
        UUID(GUID).bytes_le, start, start+80000,
    )
    layout = gpt_edit._rebuild(layout, bytes(table))
    with pytest.raises(ValueError, match="LBA"):
        fmt._select(layout, SLOT, GUID, "")


def test_bounded_diagnosis(scratch, monkeypatch):
    disk = prepared(scratch)
    before = digest(disk.path)
    calls = []
    read = image.read_at

    def track(stream, offset, length):
        calls.append((offset, length))
        return read(stream, offset, length)

    monkeypatch.setattr(image, "read_at", track)
    plan = fmt.diagnose(disk, SLOT, GUID, "test")
    assert calls == [(0, 512), (512, 16896), (disk.size - 16896, 16896)]
    assert plan["status"] == "preview" and plan["metadata_checked"] is False
    assert not {"backup_path", "confirmation"} & plan.keys() and str(scratch) not in str(plan)
    assert plan["label"] == "TEST" and plan["start"] == MIB and plan["slot"] == SLOT
    assert list(scratch.iterdir()) == [disk.path] and digest(disk.path) == before


def test_invalid_selectors_and_sources(scratch):
    disk = prepared(scratch)
    before = digest(disk.path)
    invalid = [
        (disk, slot, guid, "") for slot, guid in (
            (True, GUID), (0, GUID), (129, GUID), ("8", GUID), (8.0, GUID),
            (1, GUID), (2, GUID), (SLOT, None), (SLOT, GUID + " "), (SLOT, str(UUID(int=0))),
        )
    ]
    invalid += [
        (disk, SLOT, GUID, label)
        for label in (None, 0, False, "汉", "x" * 12, " name", "name ", ".", "A/B", "A\n", "x\0")
    ]
    invalid += [
        (source, SLOT, GUID, "") for source in (
            replace(disk, number=1), replace(disk, identity=None), replace(disk, sector=1024),
            replace(disk, path=disk.path.with_suffix(".VHDX")),
            image.CandidateDisk(disk.name, disk.size, "RAW", 512, path=disk.path, identity=disk.identity),
        )
    ]
    for args in invalid:
        with pytest.raises(ValueError):
            fmt.diagnose(*args)
        if os.name == "nt":
            with pytest.raises(ValueError):
                fmt.preflight(*args)
            with pytest.raises(ValueError):
                fmt.execute(*args, "invalid")
    assert list(scratch.iterdir()) == [disk.path] and digest(disk.path) == before


@pytest.mark.parametrize("fault", ["msr", "recovery", "readonly", "short", "damaged"])
def test_ineligible_partition(scratch, fault):
    disk = prepared(
        scratch, kind=fault if fault in ("msr", "recovery") else "basic",
        attrs=1 << 60 if fault == "readonly" else 0, length=32*MIB if fault == "short" else None,
    )
    if fault == "damaged":
        with disk.path.open("r+b") as f:
            f.seek(disk.size - disk.sector)
            f.write(b"X")
        disk = image.raw_source(disk.path)
    before = digest(disk.path)
    with pytest.raises(ValueError):
        fmt.diagnose(disk, SLOT, GUID)
    if os.name == "nt":
        with pytest.raises(ValueError):
            fmt.preflight(disk, SLOT, GUID)
    assert list(scratch.iterdir()) == [disk.path] and digest(disk.path) == before


@WINDOWS
@pytest.mark.parametrize("fault", ["token", "label", "replace", "stamp", "original", "gpt", "busy", "exists"])
def test_stale_or_locked(scratch, monkeypatch, fault):
    disk = prepared(scratch)
    if fault in ("original", "gpt"):
        monkeypatch.setattr(fmt.deep, "_stamp", lambda *_: bytes(32))
    plan = fmt.preflight(disk, SLOT, GUID)
    token, backup = plan["confirmation"], Path(plan["backup_path"])
    if fault == "replace":
        disk.path.rename(scratch / "previous.img")
        disk = prepared(scratch)
    if fault in ("stamp", "original", "gpt"):
        # Changing only unrelated data must expire the file revision. Even if a
        # stale stamp were returned, the saved prefix itself remains token-bound.
        if fault == "gpt":
            layout = gpt_edit.begin(disk, local=True).original
            entries = bytearray(layout.primary[512:])
            entries[56] = ord("X")  # unrelated partition's name, valid CRCs on both sides
            changed = gpt_edit._rebuild(layout, bytes(entries))
            with disk.path.open("r+b") as f:
                f.seek(512)
                f.write(changed.primary)
                f.seek(disk.size - len(changed.backup))
                f.write(changed.backup)
        else:
            with disk.path.open("r+b") as f:
                f.seek(5*MIB if fault == "stamp" else MIB + plan["write_bytes"] - 1)
                f.write(b"!")
        os.utime(disk.path, ns=(disk.path.stat().st_atime_ns, disk.identity[-1]))
        disk = image.raw_source(disk.path)
    if fault == "exists":
        backup.write_bytes(b"occupied")
    before, files = digest(disk.path), set(scratch.iterdir())
    if fault == "busy":
        with disk.path.open("rb"), pytest.raises(OSError):
            fmt.execute(disk, SLOT, GUID, "", token)
    else:
        with pytest.raises(ValueError):
            fmt.execute(
                disk, SLOT, GUID, "NEW" if fault == "label" else "",
                "bad" if fault == "token" else token,
            )
    assert set(scratch.iterdir()) == files and digest(disk.path) == before
    if fault == "exists":
        assert backup.read_bytes() == b"occupied"


@WINDOWS
@pytest.mark.parametrize("when", ["preview", "verify", "commit"])
def test_cancel(scratch, when):
    disk = prepared(scratch)
    before = digest(disk.path)
    token = fmt.preflight(disk, SLOT, GUID)["confirmation"]
    stop = Event()
    with pytest.raises(CancelledError):
        if when == "preview":
            fmt.preflight(disk, SLOT, GUID, cancel=stop, progress=lambda *_: stop.set())
        else:
            fmt.execute(
                disk, SLOT, GUID, "", token, cancel=stop,
                progress=lambda *_: stop.set() if when == "verify" else None,
                committing=stop.set if when == "commit" else None,
            )
    assert list(scratch.iterdir()) == [disk.path] and digest(disk.path) == before


@WINDOWS
@pytest.mark.parametrize("fault", ["backup", "race", 1, 2, 3, 4, 5, "verify", "rollback"])
def test_failure_and_rollback(scratch, monkeypatch, fault):
    disk = prepared(scratch)
    before = digest(disk.path)
    plan = fmt.preflight(disk, SLOT, GUID)
    backup = Path(plan["backup_path"])
    calls = []
    write = fmt.repair._write

    def inject(stream, offset, data):
        calls.append(offset)
        if len(calls) == fault or (fault == "rollback" and len(calls) == 3):
            stream.seek(offset)
            stream.write(data[:-1])
            raise OSError("partial write")
        if fault == "rollback" and len(calls) == 4:
            raise OSError("failed rollback")
        write(stream, offset, data)

    def fail(*args):
        raise OSError("failed readback")

    monkeypatch.setattr(fmt.repair, "_write", inject)
    if fault == "backup":
        monkeypatch.setattr(fmt.target.Staged, "verify", fail)
    if fault == "race":
        publish = fmt.target.Staged.publish

        def late(staged, path):
            path.write_bytes(b"occupied")
            publish(staged, path)

        monkeypatch.setattr(fmt.target.Staged, "publish", late)
    if fault == "verify":
        monkeypatch.setattr(fmt, "_verify", fail)
    with pytest.raises(OSError) as error:
        fmt.execute(disk, SLOT, GUID, "", plan["confirmation"])
    assert str(backup) in str(error.value)
    if fault in ("backup", "race"):
        assert not calls and not list(scratch.glob(".od-*.tmp"))
        assert backup.read_bytes() == b"occupied" if fault == "race" else not backup.exists()
    else:
        offsets = [w["offset"] for w in plan["writes"]]
        count = fault if type(fault) is int else (3 if fault == "rollback" else 5)
        attempted = offsets[:count]
        assert calls == attempted + attempted[::-1]
        assert backup.read_bytes() == b"P"*plan["write_bytes"]
        assert ("无法确认已回滚" if fault == "rollback" else "已回滚并核对") in str(error.value)
    assert (digest(disk.path) == before) is (fault != "rollback")
