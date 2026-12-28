"""Exercise each forward write and refuse unrelated later bytes on private images."""

from concurrent.futures import CancelledError
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from uuid import UUID

import pytest

from opendisk import fat_format, gpt_edit, gpt_init, image, recovery_log, single_recovery as recovery
from test_fat_format import GUID, MIB, SLOT, digest, prepared
from test_gpt_edit import check_tsk, create, delete, synthetic
from test_gpt_init import blank
from test_gpt_repair import WINDOWS
from test_single_recovery_faults import crash

pytestmark = WINDOWS


@pytest.fixture
def work(monkeypatch):
    with TemporaryDirectory() as temp, TemporaryDirectory() as logs:
        monkeypatch.setenv("LOCALAPPDATA", logs)
        yield Path(temp)


def start(work, operation, stop, cut, n=512, ops=None):
    if operation == "edit":
        path = work / "测试 镜像.img"
        path.write_bytes(synthetic(n))
        params = ops or [delete(), create(3, 5, "重新创建")]
    elif operation == "init":
        path = blank(work, n).path
        params = []
    else:
        path = prepared(work, n).path
        params = [SLOT, GUID, "TEST"]
    original = digest(path)
    disk = crash(path, operation, json.dumps(params), stop, cut, sector=n)
    archive, = work.glob("*.odgpt" if operation == "edit" else "*.bak")
    return disk, archive, original


def files(work):
    return {p: digest(p) for folder in (work, Path(os.environ["LOCALAPPDATA"]))
            for p in folder.rglob("*") if p.is_file()}


@pytest.mark.parametrize("operation, stop, cut, n", [
    ("edit", 1, 152, 512),
    ("edit", 2, 24, 4096),
    ("edit", 3, 152, 4096),
    ("edit", 4, 24, 512),
    ("init", 1, 24, 4096),
    ("init", 2, 24, 512),
    ("init", 3, 462, 4096),
    *(("format", stop, 256, 512) for stop in range(1, 6)),
])
def test_interrupted_write(work, operation, stop, cut, n):
    disk, archive, original = start(work, operation, stop, cut, n)
    old = files(work)
    plan = recovery.preflight(disk, archive)
    assert plan["operation"] == operation and plan["status"] == "ready", plan
    assert plan["payload_verified"] and plan["journal_verified"]
    assert len(plan["writes"]) == stop and plan["total_regions"] == (10 if operation == "format" else 5)
    assert [row["state"] for row in plan["regions"]].count("partial") == 1
    assert not Path(plan["backup_path"]).exists()
    assert old == files(work)
    result = recovery.execute(disk, archive, plan["confirmation"])
    assert result["verified"] and result["status"] == "saved"
    assert result["writes"] == plan["writes"]
    assert digest(archive) == old[archive] and digest(disk.path) == original
    assert digest(Path(plan["backup_path"])).hex() == result["backup_sha256"]
    if operation == "edit":
        check_tsk(disk.path, n, [(4, 3), (10, 2)])
    current = image.raw_source(disk.path, n)
    status = recovery.preflight(current, archive)
    assert status["status"] == "original" and "confirmation" not in status
    with pytest.raises(ValueError):
        recovery.execute(current, archive, plan["confirmation"])


@pytest.mark.parametrize("op, cut", [(create(), 144), (delete(), 912)])
def test_create_or_delete_only(work, op, cut):
    disk, archive, before = start(work, "edit", 1, cut, ops=[op])
    plan = recovery.preflight(disk, archive)
    assert [w["region"] for w in plan["writes"]] == ["backup_array"]
    assert recovery.execute(disk, archive, plan["confirmation"])["verified"]
    assert digest(disk.path) == before


@pytest.mark.parametrize("operation", ["edit", "init", "format"])
@pytest.mark.parametrize("change", ["no-log", "truncated", "outsider", "unknown", "backup", "cancel"])
def test_refuse_changes(work, monkeypatch, operation, change):
    disk, archive, _ = start(work, operation, 2, 24)
    plan = recovery.preflight(disk, archive)
    assert plan["status"] == "ready"
    log, = Path(os.environ["LOCALAPPDATA"]).rglob("*.odlog")
    if change == "no-log":
        monkeypatch.setenv("LOCALAPPDATA", str(work))
    elif change == "truncated":
        log.write_bytes(log.read_bytes()[:-8])
    elif change == "backup":
        with archive.open("r+b") as f:
            f.seek(10)
            f.write(b"bad backup")
    elif change in ("outsider", "unknown"):
        # Change the data area or the range just interrupted, even if mtime is restored.
        pos = 2*MIB if change == "outsider" else next(
            r["offset"] for r in plan["regions"] if r["state"] == "partial"
        )
        with disk.path.open("r+b") as f:
            f.seek(pos)
            f.write(b"keep later bytes")
        os.utime(disk.path, ns=(disk.identity[-1], disk.identity[-1]))
    current = image.raw_source(disk.path, 512)
    protected = files(work)
    if change == "cancel":
        for function, args in [(recovery.preflight, ()), (recovery.execute, (plan["confirmation"],))]:
            stop = Event()
            with pytest.raises(CancelledError):
                function(current, archive, *args, cancel=stop, progress=lambda *_: stop.set())
    else:
        if change == "backup" and operation != "format":
            with pytest.raises(ValueError):
                recovery.preflight(current, archive)
        else:
            report = recovery.preflight(current, archive)
            assert report["status"] == "blocked" and not report["writes"] and "confirmation" not in report
        with pytest.raises(ValueError):
            recovery.execute(current, archive, plan["confirmation"])
    assert files(work) == protected


@pytest.mark.parametrize("operation", ["edit", "init", "format"])
def test_completed_cannot_be_recovered(work, operation):
    if operation == "edit":
        path = work / "complete.img"
        path.write_bytes(synthetic())
        disk = image.raw_source(path, 512)
        ops = [delete()]
        token = gpt_edit.begin(disk, local=True).plan(ops).confirmation(disk)
        result = gpt_edit.save(disk, ops, token)
    elif operation == "init":
        disk = blank(work)
        result = gpt_init.execute(disk, gpt_init.preflight(disk)["confirmation"])
    else:
        disk = prepared(work)
        args = SLOT, GUID, "TEST"
        result = fat_format.execute(disk, *args, fat_format.preflight(disk, *args)["confirmation"])
    source = Path(result["backup_path"])
    current = image.raw_source(disk.path, 512)
    saved = files(work)
    plan = recovery.preflight(current, source)
    assert plan["status"] == "completed" and "confirmation" not in plan
    with pytest.raises(ValueError):
        recovery.execute(current, source, "0"*64)
    assert saved == files(work)


def test_format_binds_bytes_outside_prefix_even_with_stale_stamp(work, monkeypatch):
    disk = prepared(work)
    monkeypatch.setattr(fat_format.deep, "_stamp", lambda *_: bytes(32))
    args = SLOT, GUID, "TEST"
    plan = fat_format.preflight(disk, *args)
    with disk.path.open("r+b") as stream:
        stream.seek(5*MIB)
        stream.write(b"new file contents")
    current = image.raw_source(disk.path, 512)
    before = files(work)
    with pytest.raises(ValueError):
        fat_format.execute(current, *args, plan["confirmation"])
    assert files(work) == before


def test_init_identical_raw_backups_have_independent_logs(work):
    cases = []
    for number in range(2):
        folder = work / str(number)
        folder.mkdir()
        cases.append(start(folder, "init", 2, 24))
    assert digest(cases[0][1]) == digest(cases[1][1])
    assert len(list(Path(os.environ["LOCALAPPDATA"]).rglob("*.odlog"))) == 2
    for disk, archive, _ in cases:
        other = next(a for _, a, _ in cases if a != archive)
        assert recovery.preflight(disk, other)["status"] == "blocked"
        assert recovery.preflight(disk, archive)["status"] == "ready"


def test_format_rejects_changed_gpt_even_with_both_crcs_valid(work):
    disk, source, _ = start(work, "format", 2, 24)
    session = gpt_edit.begin(disk, local=True)
    updated = session.plan([dict(action="delete", slot=1, partition_guid=str(UUID(int=1)))])
    with disk.path.open("r+b") as f:
        f.seek(512)
        f.write(updated.layout.primary)
        f.seek(disk.size-len(updated.layout.backup))
        f.write(updated.layout.backup)
    current = image.raw_source(disk.path, 512)
    plan = recovery.preflight(current, source)
    assert plan["status"] == "blocked" and "confirmation" not in plan


@pytest.mark.parametrize("operation", ["edit", "init", "format"])
def test_forward_write_outside_metadata_cannot_be_verified(work, monkeypatch, operation):
    if operation == "edit":
        path = work / "edit.img"
        path.write_bytes(synthetic())
        disk = image.raw_source(path, 512)
        ops = [delete()]
        token = gpt_edit.begin(disk, local=True).plan(ops).confirmation(disk)
        save, args = gpt_edit.save, (disk, ops, token)
    elif operation == "init":
        disk = blank(work)
        save, args = gpt_init.execute, (disk, gpt_init.preflight(disk)["confirmation"])
    else:
        disk = prepared(work)
        volume = disk, SLOT, GUID, "TEST"
        save, args = fat_format.execute, (*volume, fat_format.preflight(*volume)["confirmation"])
    write = recovery.repair._write
    calls = []

    def stray(stream, pos, data):
        write(stream, pos, data)
        if not calls:
            write(stream, 2*MIB, b"unexpected bytes")
        calls.append(pos)

    monkeypatch.setattr(recovery.repair, "_write", stray)
    with pytest.raises(OSError, match="无法确认已回滚"):
        save(*args)
    assert calls and calls == calls[::-1]
    source, = work.glob("*.odgpt" if operation == "edit" else "*.bak")
    plan = recovery.preflight(image.raw_source(disk.path, 512), source)
    assert plan["status"] == "blocked" and plan["payload_verified"] is False
