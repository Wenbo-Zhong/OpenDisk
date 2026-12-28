"""Fault injection on temporary regular RAW files. Never attach or mount an image."""

from concurrent.futures import CancelledError
from hashlib import sha256
import json
import os
from pathlib import Path
import struct
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
from uuid import UUID
from zipfile import ZipFile, ZIP_STORED

import pytest

from opendisk import export_target as target, fat_format as fmt, gpt_edit as edit
from opendisk import gpt_init, gpt_repair as repair, image
from test_gpt_repair import WINDOWS

pytestmark = WINDOWS
MIB, N = 1 << 20, 512
SIZE, LENGTH = 96 * MIB, 40 * MIB
HIGH, LOW = 48 * MIB, MIB
GUID = UUID(int=8)
# A 40 MiB volume with one sector per cluster needs two 630-sector FATs.
FAT = 630 * N
PREFIX = 32 * N + 2 * FAT + N
WRITES = [
    (SIZE - N - 16384, 16384), (SIZE - N, N), (2 * N, 16384), (N, N),
]
for start in (HIGH, LOW):
    WRITES.extend([
        (start + 32*N, FAT), (start + 32*N + FAT, FAT),
        (start + 32*N + 2*FAT, N), (start + N, 31*N), (start, N),
    ])


def _prefix(seed):
    # Distinguish both partitions and neighboring sectors, including the root.
    return b"".join(bytes([(i + seed) % 255 + 1]) * N for i in range(PREFIX // N))


def _create(path, segments):
    with path.open("xb") as stream:
        for pos, data in segments:
            stream.seek(pos)
            stream.write(data)


def _check_image(case, *changes):
    """Compare every byte, including the gaps and both partitions' untouched tails."""
    zeros = bytes(MIB)
    with case.disk.path.open("rb") as stream:
        for offset in range(0, SIZE, MIB):
            block = bytearray(zeros)
            for pos, data in (*case.base, *changes):
                if offset <= pos < offset + MIB:
                    assert pos + len(data) <= offset + MIB
                    block[pos-offset:pos-offset+len(data)] = data
            assert stream.read(MIB) == block, f"image differs at MiB {offset // MIB}"
        assert not stream.read(1)


def _check_backup(case):
    assert case.backup.suffix == ".odbak"
    assert set(case.disk.path.parent.iterdir()) == {case.disk.path, case.backup}
    with ZipFile(case.backup) as archive:
        assert sorted(archive.namelist()) == ["fat32-1.bin", "fat32-8.bin", "gpt.bin", "manifest.json"]
        assert all(member.compress_type == ZIP_STORED for member in archive.infolist())
        assert archive.read("gpt.bin") == case.layout.raw
        assert archive.read("fat32-1.bin") == case.high
        assert archive.read("fat32-8.bin") == case.low
        manifest = json.loads(archive.read("manifest.json"))
        assert (manifest["size"], manifest["sector"]) == (SIZE, N)
        assert manifest["gpt_sha256"] == sha256(case.layout.raw).hexdigest()
        assert manifest["expected_gpt_sha256"] == sha256(case.plan.layout.raw).hexdigest()
        assert len(manifest["prefixes"]) == 2
        for item, volume in zip(manifest["prefixes"], case.plan.formats):
            assert (item["slot"], item["partition_guid"]) == (volume.slot, volume.guid)
            assert (item["offset"], item["length"]) == (volume.start, PREFIX)
            assert item["member"] == f"fat32-{volume.slot}.bin"
            assert item["sha256"] == sha256(archive.read(item["member"])).hexdigest()


@pytest.fixture
def batch(tmp_path):
    with TemporaryDirectory(dir=tmp_path) as root:
        path = Path(root) / "批量.img"
        layout = gpt_init._empty_gpt(SimpleNamespace(sector=N, size=SIZE), b"faults")
        table = bytearray(16384)
        struct.pack_into(
            "<16s16sQQ", table, 7 * 128, UUID(edit.TYPES["basic"]).bytes_le,
            GUID.bytes_le, LOW // N, (LOW + LENGTH) // N - 1,
        )
        layout = edit._rebuild(layout, bytes(table))
        high, low = _prefix(113), _prefix(17)
        base = [
            (0, layout.mbr + layout.primary), (LOW, low), (HIGH, high),
            (LOW + LENGTH - N, b"L" * N), (HIGH + LENGTH - N, b"H" * N),
            (SIZE - len(layout.backup), layout.backup),
        ]
        _create(path, base)
        disk = image.raw_source(path, N)
        ops = [
            dict(action="create", start=HIGH, length=LENGTH, name="新卷", alignment="mib"),
            dict(action="format", create_index=1, label="DATA"),
            dict(action="format", slot=8, partition_guid=str(GUID), label="EXISTING"),
        ]
        plan = edit.begin(disk, local=True).plan(ops)
        report = plan.report()
        assert [(w["offset"], w["length"]) for w in report["writes"]] == WRITES
        assert report["write_bytes"] == 2 * (N + 16384 + PREFIX)
        assert [(v.start, v.slot) for v in plan.formats] == [(HIGH, 1), (LOW, 8)]
        assert list(path.parent.iterdir()) == [path]
        yield SimpleNamespace(
            disk=disk, ops=ops, plan=plan, token=plan.confirmation(disk),
            backup=plan.backup_path(disk), layout=layout, base=base, high=high, low=low,
        )


def test_two_volume_commit(batch, monkeypatch):
    """Positive control for the same nonzero fixture used in every fault case."""
    verify = fmt._verify
    checked = []

    def check(stream, disk, layout, volume, expected):
        verify(stream, disk, layout, volume, expected)
        checked.append((volume.start, expected))

    monkeypatch.setattr(fmt, "_verify", check)
    result = edit.save(batch.disk, batch.ops, batch.token)
    assert result["formatted"] == 2 and result["verified"] and len(result["undo_proof"]) == 64
    assert Path(result["backup_path"]) == batch.backup
    assert result["backup_sha256"] == sha256(batch.backup.read_bytes()).hexdigest()
    assert [(pos, data[71:82].rstrip()) for pos, data in checked] == [
        (HIGH, b"DATA"), (LOW, b"EXISTING"),
    ]
    _check_backup(batch)
    layout = batch.plan.layout
    _check_image(batch, (N, layout.primary), (SIZE - len(layout.backup), layout.backup), *checked)


@pytest.mark.parametrize("fault", [
    *range(1, 15), "verify-gpt", "verify-first", "verify-second", "late-corruption",
    "failed-rollback", "silent-fat-rollback", "silent-gpt-rollback",
])
def test_whole_batch_rollback(batch, monkeypatch, fault):
    write, verify = repair._write, fmt._verify
    attempts, checks, residual = [], [], []
    count = fault if isinstance(fault, int) else len(WRITES)
    skipped = {
        "failed-rollback": LOW + 32*N, "silent-fat-rollback": HIGH,
        "silent-gpt-rollback": 2*N,
    }.get(fault)

    def inject(stream, offset, data):
        attempts.append((offset, len(data)))
        if len(attempts) == 1:
            assert batch.backup.is_file()
        if len(attempts) == fault:
            # Persist a changed prefix of the failing range itself.
            half = len(data) // 2
            assert image.read_at(stream, offset, half) != data[:half]
            stream.seek(offset)
            assert stream.write(data[:half]) == half
            raise OSError("injected partial write")
        if len(attempts) > count and offset == skipped:
            residual.append((offset, image.read_at(stream, offset, len(data))))
            if fault == "failed-rollback":
                raise OSError("injected rollback failure")
            return  # Simulate a lost rollback write that reported success.
        write(stream, offset, data)
        if fault == "late-corruption" and len(attempts) == len(WRITES):
            # The first boot record had passed the per-write readback.
            stream.seek(HIGH)
            stream.write(b"!")

    def check(stream, disk, layout, volume, expected):
        checks.append((len(attempts), volume.start))
        verify(stream, disk, layout, volume, expected)
        if fault == "verify-first" or len(checks) == 2 and fault != "late-corruption":
            raise OSError("injected verification failure")

    monkeypatch.setattr(repair, "_write", inject)
    monkeypatch.setattr(fmt, "_verify", check)
    if fault == "verify-gpt":
        monkeypatch.setattr(repair, "_plan", lambda *_: SimpleNamespace(status="blocked"))
    with pytest.raises(OSError) as error:
        edit.save(batch.disk, batch.ops, batch.token)
    assert attempts == WRITES[:count] + WRITES[:count][::-1]
    if isinstance(fault, int) or fault == "verify-gpt":
        assert not checks
    elif fault in ("verify-first", "late-corruption"):
        assert checks == [(14, HIGH)]
    else:
        assert checks == [(14, HIGH), (14, LOW)]
    message = str(error.value)
    if skipped is None:
        assert "已回滚" in message and "无法确认已回滚" not in message
    else:
        assert "无法确认已回滚" in message
        assert len(residual) == 1 and residual[0][0] == skipped
    _check_image(batch, *residual)
    _check_backup(batch)


def test_damaged_rollback_read_is_never_copied(batch, monkeypatch):
    """Reject just the corrupt bytes and continue restoring all other ranges."""
    read, write = target.Staged.read_at, repair._write
    writes, residual, corrupted = [], [], []

    def fail(stream, disk, layout, volume, expected):
        residual.append((LOW, image.read_at(stream, LOW, N)))
        raise OSError("force rollback")

    def corrupt(staged, offset, length):
        data = read(staged, offset, length)
        if residual and not corrupted:
            corrupted.append(data)
            return bytes([data[0] ^ 1]) + data[1:]
        return data

    def record(stream, offset, data):
        writes.append((offset, len(data)))
        write(stream, offset, data)

    monkeypatch.setattr(fmt, "_verify", fail)
    monkeypatch.setattr(target.Staged, "read_at", corrupt)
    monkeypatch.setattr(repair, "_write", record)
    with pytest.raises(OSError, match="无法确认已回滚"):
        edit.save(batch.disk, batch.ops, batch.token)
    assert corrupted == [batch.low[:N]]
    assert writes == WRITES + WRITES[:-1][::-1]
    _check_image(batch, *residual)
    _check_backup(batch)


@pytest.mark.parametrize("fault", ["write", "readback", "race", "flush"])
def test_backup_failure_never_writes_image(batch, monkeypatch, fault):
    stage = target.Staged
    publish, flush, read = stage.publish, stage.flush, stage.read_at
    triggered, writes = [], []

    def short(staged, data):
        triggered.append("write")
        raise OSError("backup write failed")

    def corrupt(staged, offset, length):
        data = read(staged, offset, length)
        if not staged.committed and data and not triggered:
            triggered.append("readback")
            return bytes([data[0] ^ 1]) + data[1:]
        return data

    def race(staged, path):
        triggered.append("race")
        assert path == batch.backup
        with path.open("xb") as occupied:
            occupied.write(b"keep")
        publish(staged, path)

    def fail_flush(staged):
        if staged.committed:
            triggered.append("flush")
            raise OSError("post-publication flush failed")
        flush(staged)

    method, replacement = {
        "write": ("write", short), "readback": ("read_at", corrupt),
        "race": ("publish", race), "flush": ("flush", fail_flush),
    }[fault]
    monkeypatch.setattr(stage, method, replacement)
    monkeypatch.setattr(repair, "_write", lambda _, pos, data: writes.append(pos))
    with pytest.raises(OSError) as error:
        edit.save(batch.disk, batch.ops, batch.token)
    assert set(triggered) == {fault} and not writes
    if fault in ("write", "readback"):
        assert list(batch.disk.path.parent.iterdir()) == [batch.disk.path]
    elif fault == "race":
        assert batch.backup.read_bytes() == b"keep"
        assert set(batch.disk.path.parent.iterdir()) == {batch.disk.path, batch.backup}
    else:
        assert "未写入镜像" in str(error.value) and str(batch.backup) in str(error.value)
        _check_backup(batch)
    _check_image(batch)


@pytest.mark.parametrize("fault", [
    "cancel", "cancel-progress", "cancel-commit", "token", "label", "order",
    "payload", "prefix", "replace", "busy", "exists",
])
def test_aborted_or_stale_batch(batch, monkeypatch, fault):
    disk, ops, token, stop = batch.disk, batch.ops, batch.token, Event()
    writes = []
    monkeypatch.setattr(repair, "_write", lambda _, pos, data: writes.append(pos))
    if fault == "cancel":
        stop.set()
    elif fault == "token":
        token = "invalid"
    elif fault == "label":
        ops[2]["label"] = "DIFFERENT"
    elif fault == "order":
        ops[1], ops[2] = ops[2], ops[1]
    elif fault == "replace":
        disk.path.rename(disk.path.with_name("old.img"))
        _create(disk.path, batch.base)
        os.utime(disk.path, ns=(disk.path.stat().st_atime_ns, disk.identity[-1]))
    elif fault in ("payload", "prefix"):
        pos = LOW + 3*MIB if fault == "payload" else HIGH + PREFIX - 1
        with disk.path.open("r+b") as stream:
            stream.seek(pos)
            stream.write(b"!")
        batch.base.append((pos, b"!"))
        os.utime(disk.path, ns=(disk.path.stat().st_atime_ns, disk.identity[-1]))
        disk = image.raw_source(disk.path, N)
    elif fault == "exists":
        batch.backup.write_bytes(b"keep")
    files = set(disk.path.parent.iterdir())
    if fault == "busy":
        with disk.path.open("rb"), pytest.raises(OSError):
            edit.save(disk, ops, token)
    else:
        with pytest.raises(CancelledError if fault.startswith("cancel") else ValueError):
            edit.save(
                disk, ops, token, cancel=stop,
                progress=(lambda *_: stop.set()) if fault == "cancel-progress" else None,
                committing=stop.set if fault == "cancel-commit" else None,
            )
    assert not writes and set(disk.path.parent.iterdir()) == files
    if fault == "exists":
        assert batch.backup.read_bytes() == b"keep"
    _check_image(batch)
