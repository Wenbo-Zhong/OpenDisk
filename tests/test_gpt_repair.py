"""Single-mirror repairs on disposable, protective-MBR RAW images."""

import io
import os
from pathlib import Path
import struct
import zlib

import pytest

from opendisk import gpt_repair as repair, image


def sample(n=512, blocks=128, damaged="primary"):
    raw = bytearray(n * blocks)
    raw[510:512] = b"\x55\xaa"
    struct.pack_into("<B3xII", raw, 450, 0xEE, 1, blocks - 1)
    entries = bytearray(16384)
    entries[:32] = bytes(range(32))
    struct.pack_into("<QQ", entries, 32, 40, 48)
    entries[56:60] = "文档".encode("utf-16le")
    raw[40 * n : 41 * n] = b"V" * n
    end = blocks - 1
    for side, lba, pos in [("primary", 1, 2), ("backup", end, end - 16384 // n)]:
        raw[pos * n : pos * n + len(entries)] = entries
        h = memoryview(raw)[lba * n : lba * n + 92]
        struct.pack_into(
            "<8sIIII4Q16sQIII", h, 0, b"EFI PART", 65536, 92, 0, 0,
            lba, blocks - lba, 2 + 16384 // n, end - 16384 // n - 1,
            bytes(range(32, 48)), pos, 128, 128, zlib.crc32(entries),
        )
        struct.pack_into("<I", h, 16, zlib.crc32(h))
        if side == damaged:
            h[16] ^= 1
    return raw


WINDOWS = pytest.mark.skipif(os.name != "nt", reason="Windows local files only")


def recalc(raw, start, length=92):
    struct.pack_into("<I", raw, start + 16, 0)
    struct.pack_into("<I", raw, start + 16, zlib.crc32(raw[start:start + length]))


@pytest.mark.parametrize("n", [512, 4096])
@pytest.mark.parametrize("side", ["primary", "backup"])
@pytest.mark.parametrize("problem", ["signature", "header", "missing", "crc", "array", "blank"])
def test_single_mirror(tmp_path, n, side, problem):
    good = sample(n, damaged=None)
    raw = good.copy()
    header = n if side == "primary" else len(raw) - n
    table = 2 * n if side == "primary" else header - 16384
    start = min(header, table)
    if problem == "blank":
        raw[start:start + 16384 + n] = bytes(16384 + n)
    elif problem == "missing":
        raw[header:header + n] = bytes(n)
    elif problem == "array":
        raw[table + 88] ^= 1
    elif problem == "header":
        raw[header:header + 8] = bytes(8)
    elif problem == "signature":
        raw[header] ^= 1
    else:
        raw[header + 16] ^= 1
    path = tmp_path / "样本.dd"
    path.write_bytes(raw)
    disk = image.inspect(path)
    report = repair.preflight(disk)
    assert report["status"] == "ready" and report["target"] == side
    assert report["source"] != side and report["sector"] == n
    assert (report["offset"], report["length"]) == (start, n + 16384)
    assert "backup_path" not in report and "confirmation" not in report
    expected = []
    if problem in ("array", "blank"):
        expected.append(dict(offset=table, length=16384))
    if problem != "array":
        expected.append(dict(offset=header, length=n))
    assert report["writes"] == expected
    assert report["write_bytes"] == sum(x["length"] for x in expected)
    assert list(tmp_path.iterdir()) == [path] and path.read_bytes() == raw
    with path.open("r+b") as stream:
        plan = repair._plan(stream, n, len(raw))
        if os.name == "nt":
            repair._commit(stream, plan, tmp_path / "old")
            assert (tmp_path / "old").read_bytes() == raw[start:start + 16384 + n]
        else:
            repair._apply(stream, plan)
    assert path.read_bytes() == good
    assert image.inspect(path).gpt_health["mirror_agreement"]
    # Independent layout check through The Sleuth Kit, on these same fixtures.
    import pytsk3 as tsk
    from opendisk.tsk import VolumeImage
    from types import SimpleNamespace

    with path.open("rb") as stream:
        bounded = VolumeImage(SimpleNamespace(f=stream, base=0, length=len(raw), cancel=None))
        volume = tsk.Volume_Info(bounded, type=tsk.TSK_VS_TYPE_GPT)
        assert volume.info.block_size == n
        assert [
            (e.start, e.len) for e in volume if e.flags & tsk.TSK_VS_PART_FLAG_ALLOC
        ] == [(40, 9)]


@pytest.mark.parametrize("side", ["primary", "backup"])
def test_nonstandard_valid_conflict(side, tmp_path):
    raw = sample(damaged=None)
    start = 512 if side == "primary" else 127 * 512
    table = 1024 if side == "primary" else start - 16384
    struct.pack_into("<I", raw, start + 12, 96)
    struct.pack_into("<I", raw, start + 80, 1)
    struct.pack_into("<I", raw, start + 88, zlib.crc32(raw[table:table + 128]))
    recalc(raw, start, 96)
    path = tmp_path / "conflict.img"
    path.write_bytes(raw)
    disk = image.inspect(path)
    assert disk.gpt_health["mirror_agreement"] is False
    assert repair.preflight(disk)["status"] == "blocked"


@pytest.mark.parametrize(
    "mode", ["small", "unaligned", "both_bad", "conflict", "hybrid", "no_mbr",
             "wrong_size", "wrong_sector", "guid", "duplicate", "overlap", "padding",
             "oversize", "usable", "moved", "bad_pointer", "different_table", "revision"]
)
def test_blocked(mode, tmp_path):
    raw = sample()
    backup = 127 * 512
    entries = backup - 16384
    if mode == "small":
        raw = raw[:1024]
    elif mode == "unaligned":
        raw.pop()
    elif mode == "both_bad":
        raw[backup + 16] ^= 1
    elif mode == "conflict":
        raw[512 + 56] ^= 1
        recalc(raw, 512)
    elif mode == "hybrid":
        raw[466] = 7
    elif mode == "no_mbr":
        raw[510] = 0
    elif mode == "wrong_size":
        raw[458] ^= 1
    elif mode == "guid":
        raw[backup + 56:backup + 72] = bytes(16)
        recalc(raw, backup)
    elif mode in ("duplicate", "overlap"):
        raw[entries + 128:entries + 256] = raw[entries:entries + 128]
        if mode == "duplicate":
            struct.pack_into("<QQ", raw, entries + 160, 50, 52)
        else:
            raw[entries + 144] ^= 1
        raw[1024:1024 + 16384] = raw[entries:backup]
        struct.pack_into("<I", raw, backup + 88, zlib.crc32(raw[entries:backup]))
        recalc(raw, backup)
        raw[512:1024] = bytes(512)
    elif mode == "padding":
        raw[512 + 100] = 1
    elif mode == "oversize":
        struct.pack_into("<I", raw, backup + 80, 2**32 - 1)
        recalc(raw, backup)
    elif mode == "usable":
        struct.pack_into("<Q", raw, backup + 40, 3)
        recalc(raw, backup)
        raw[512:1024] = bytes(512)
    elif mode == "moved":
        struct.pack_into("<Q", raw, 512 + 72, 8)
    elif mode == "bad_pointer":
        struct.pack_into("<Q", raw, 512 + 72, 2**64 - 1)
        recalc(raw, 512)
    elif mode == "different_table":
        raw[1024] ^= 1
    elif mode == "revision":
        raw[backup + 8] = 1
        recalc(raw, backup)
        raw[512:1024] = bytes(512)
    path = tmp_path / "img.raw"
    path.write_bytes(raw)
    disk = image.inspect(path, 4096 if mode == "wrong_sector" else 512)
    report = repair.preflight(disk)
    assert report["status"] == "blocked" and not report["writes"]
    assert not report["write_bytes"] and not report["length"]
    if os.name == "nt":
        assert repair.preflight(disk, local=True) == report
        with pytest.raises(ValueError):
            repair.execute(disk, "wrong")
    assert list(tmp_path.iterdir()) == [path] and path.read_bytes() == raw


def test_bounded_reads():
    class CountReads(io.BytesIO):
        def read(self, size):
            calls.append((self.tell(), size))
            return super().read(size)

    for n in [512, 4096]:
        calls = []
        raw = sample(n)
        struct.pack_into("<Q", raw, n + 72, 44)
        recalc(raw, n)
        assert repair._plan(CountReads(raw), n, len(raw)).status == "blocked"
        assert calls == [(0, n), (n, n + 16384), (len(raw) - n - 16384, n + 16384)]


@WINDOWS
@pytest.mark.parametrize("invalid", [
    r"\\.\PhysicalDrive0", r"\\?\GLOBALROOT\Device\Harddisk0", r"\\server\share\x",
    r"C:\a.img:stream", r"X:folder\disk.dd", r"..\disk.img", "CON", "NUL.bin",
])
def test_reject_before_open(invalid, monkeypatch):
    monkeypatch.setattr(image, "inspect", lambda *a: pytest.fail("unexpected open"))
    with pytest.raises(ValueError):
        repair.inspect_local(invalid)


@WINDOWS
def test_source_boundary_and_exclusive_access(tmp_path):
    path = tmp_path / "disk.img"
    path.write_bytes(sample())
    disk = image.inspect(path)
    report = repair.preflight(disk, local=True)
    token = report["confirmation"]
    for d in (
        image.Disk("device", disk.size, "GPT", 512, number=0, path=path, identity=disk.identity),
        image.CandidateDisk("candidate", disk.size, "GPT", 512, path=path, identity=disk.identity),
    ):
        with pytest.raises(ValueError):
            repair.preflight(d)
        with pytest.raises(ValueError):
            repair.execute(d, token)
    with path.open("rb"), pytest.raises(OSError):
        repair.execute(disk, token)
    alias = tmp_path / "alias.img"
    alias.hardlink_to(path)
    with pytest.raises(ValueError):
        repair.inspect_local(alias)
    with pytest.raises(ValueError):
        repair.execute(disk, token)
    assert not Path(report["backup_path"]).exists()
    assert path.read_bytes() == alias.read_bytes() == sample()


@WINDOWS
def test_changed_with_same_timestamp(tmp_path):
    path = tmp_path / "disk.img"
    path.write_bytes(sample())
    disk = image.inspect(path)
    token = repair.preflight(disk, local=True)["confirmation"]
    changed = sample()
    changed[0] = 1
    path.write_bytes(changed)
    os.utime(path, ns=(path.stat().st_atime_ns, disk.identity[-1]))
    assert image.inspect(path).identity == disk.identity
    with pytest.raises(ValueError, match="确认码"):
        repair.execute(disk, token)
    assert path.read_bytes() == changed and list(tmp_path.iterdir()) == [path]


@WINDOWS
def test_late_backup_conflict(tmp_path, monkeypatch):
    path = tmp_path / "disk.raw"
    path.write_bytes(sample())
    disk = repair.inspect_local(path)
    plan = repair.preflight(disk, local=True)
    backup = Path(plan["backup_path"])
    publish = repair.target.Staged.publish

    def conflict(staged, name):
        backup.write_bytes(b"keep")
        publish(staged, name)

    monkeypatch.setattr(repair.target.Staged, "publish", conflict)
    with pytest.raises(OSError):
        repair.execute(disk, plan["confirmation"])
    assert backup.read_bytes() == b"keep" and path.read_bytes() == sample()
    assert set(tmp_path.iterdir()) == {path, backup}
    with pytest.raises(ValueError, match="占用"):
        repair.preflight(disk, local=True)


@WINDOWS
@pytest.mark.parametrize("fault", ["backup", "short", "flush", "readback", "final", "rollback"])
def test_rollback(tmp_path, monkeypatch, fault):
    path = tmp_path / "disk.img"
    original = sample()
    original[512:512 + 16896] = bytes(16896)
    path.write_bytes(original)
    disk = image.inspect(path)
    plan = repair.preflight(disk, local=True)
    backup = Path(plan["backup_path"])
    fsync, read_at, write = os.fsync, image.read_at, repair._write
    calls = []

    def inject(stream, offset, data):
        calls.append((offset, len(data)))
        if len(calls) == 2 and fault in ("short", "rollback"):
            stream.seek(offset)
            stream.write(data[:7])
            raise OSError("partial write")
        if fault == "rollback" and len(calls) == 3:
            raise OSError("rollback failed")
        return write(stream, offset, data)

    def fail_flush(fd):
        if len(calls) == 2 or fault == "backup":
            raise OSError("flush failed")
        fsync(fd)

    def corrupt(stream, offset, size):
        value = read_at(stream, offset, size)
        if len(calls) == 2 and (
            (fault == "readback" and offset == 512) or (fault == "final" and offset == 0)
        ):
            return bytes(size)
        return value

    monkeypatch.setattr(repair, "_write", inject)
    if fault == "backup":
        monkeypatch.setattr(repair.target.Staged, "flush", fail_flush)
    if fault == "flush":
        monkeypatch.setattr(os, "fsync", fail_flush)
    monkeypatch.setattr(image, "read_at", corrupt)
    error = {"backup": "镜像未写入", "rollback": "无法确认已回滚"}.get(fault, "已回滚并核对")
    with pytest.raises(OSError, match=error):
        repair.execute(disk, plan["confirmation"])
    if fault != "rollback":
        assert path.read_bytes() == original
    if fault == "backup":
        assert not calls and list(tmp_path.iterdir()) == [path]
    else:
        assert backup.read_bytes() == original[512:512 + 16896]
        assert calls[:2] == [(1024, 16384), (512, 512)]


@WINDOWS
def test_backup_verification_and_lock(tmp_path, monkeypatch):
    path = tmp_path / "disk.img"
    path.write_bytes(sample())
    disk = repair.inspect_local(path)
    plan = repair.preflight(disk, local=True)
    backup = Path(plan["backup_path"])
    verify = repair.target.Staged.verify
    apply = repair._apply

    def damaged(staged, expected):
        assert not backup.exists()
        verify(staged, bytes(len(expected)))

    with monkeypatch.context() as patch:
        patch.setattr(repair.target.Staged, "verify", damaged)
        with pytest.raises(OSError, match="备份回读"):
            repair.execute(disk, plan["confirmation"])
    assert list(tmp_path.iterdir()) == [path] and path.read_bytes() == sample()

    def locked(stream, current):
        assert backup.exists() and backup.stat().st_size == plan["length"]
        for item in (path, backup):
            with pytest.raises(PermissionError):
                with item.open("r+b"):
                    pass
            with pytest.raises(PermissionError):
                item.rename(item.with_suffix(".moved"))
        apply(stream, current)

    monkeypatch.setattr(repair, "_apply", locked)
    assert repair.execute(disk, plan["confirmation"])["status"] == "repaired"


@WINDOWS
def test_same_name_replacement(tmp_path):
    path = tmp_path / "disk.img"
    path.write_bytes(sample())
    disk = repair.inspect_local(path)
    plan = repair.preflight(disk, local=True)
    old = path.rename(tmp_path / "old")
    path.write_bytes(sample())
    os.utime(path, ns=(path.stat().st_atime_ns, disk.identity[-1]))
    with pytest.raises(ValueError, match="身份"):
        repair.execute(disk, plan["confirmation"])
    with pytest.raises(ValueError, match="确认码"):
        repair.execute(repair.inspect_local(path), plan["confirmation"])
    assert set(tmp_path.iterdir()) == {old, path}
    assert path.read_bytes() == old.read_bytes() == sample()
