"""Undo must either restore every attempted range or report unverified rollback.

Reuse the forward batch's disposable, nonzero RAW fixture and independent sector
map. Never open a device or mount the image.
"""
from concurrent.futures import CancelledError
from contextlib import nullcontext
from hashlib import sha256
import os
from pathlib import Path
import shutil
from threading import Event
from types import SimpleNamespace
from zipfile import ZipFile

import pytest

from opendisk import export_target as target, gpt_batch_undo as undo
from opendisk import gpt_edit as edit, gpt_repair as repair, image
from test_gpt_batch_faults import (
    HIGH, LOW, MIB, N, PREFIX, SIZE, WRITES, _check_image, batch,
)
from test_gpt_repair import WINDOWS

pytestmark = WINDOWS

# The second volume first, then the first one, then the GPT tables.
RESTORE = WRITES[9:] + WRITES[4:9] + WRITES[:4]


@pytest.fixture
def saved(batch):
    result = edit.save(batch.disk, batch.ops, batch.token)
    path = batch.disk.path
    disk = image.raw_source(path, N)
    proof = result["undo_proof"]
    # The original fixture plus these ranges also fixes every untouched byte.
    with path.open("rb") as stream:
        current = [(pos, image.read_at(stream, pos, length)) for pos, length in RESTORE]
    plan = undo.preflight(disk, batch.backup, proof)
    assert plan["status"] == "ready"
    assert [(w["offset"], w["length"]) for w in plan["writes"]] == RESTORE
    assert plan["write_bytes"] == sum(length for _, length in RESTORE)
    backup = Path(plan["backup_path"])
    assert backup != batch.backup and backup.parent == path.parent
    assert set(path.parent.iterdir()) == {path, batch.backup}
    return SimpleNamespace(
        disk=disk, path=path, source=batch.backup, backup=backup, proof=proof,
        source_digest=result["backup_sha256"], token=plan["confirmation"],
        current=current, original=batch,
    )


def _check_still_saved(case, *additional):
    _check_image(case.original, *case.current, *additional)
    assert sha256(case.source.read_bytes()).hexdigest() == case.source_digest


def _check_rescue(case):
    assert set(case.path.parent.iterdir()) == {case.path, case.source, case.backup}
    with ZipFile(case.backup) as archive:
        assert archive.testzip() is None
        assert archive.read("gpt.bin") == case.original.plan.layout.raw
        for start, slot in [(LOW, 8), (HIGH, 1)]:
            expected = b"".join(data for pos, data in sorted(case.current)
                                if start <= pos < start + PREFIX)
            assert len(expected) == PREFIX
            assert archive.read(f"fat32-{slot}.bin") == expected


@pytest.mark.parametrize("fault", [
    *range(1, 15), "late-corruption", "rollback-error", "lost-fat-write", "lost-gpt-write",
])
def test_restore_faults(saved, monkeypatch, fault):
    attempted, remaining = [], []
    fail_at = fault if isinstance(fault, int) else len(RESTORE)
    omitted = {
        "rollback-error": HIGH, "lost-fat-write": LOW + 32*N, "lost-gpt-write": 2*N,
    }.get(fault)
    write = repair._write

    def inject(stream, pos, data):
        attempted.append((pos, len(data)))
        if len(attempted) == 1:
            assert saved.backup.is_file()
        if len(attempted) == fail_at and fault != "late-corruption":
            # The failed range itself has already changed on disk.
            length = len(data) // 2
            assert image.read_at(stream, pos, length) != data[:length]
            stream.seek(pos)
            assert stream.write(data[:length]) == length
            raise OSError("injected short restore")
        if len(attempted) > fail_at and pos == omitted:
            remaining.append((pos, image.read_at(stream, pos, len(data))))
            assert remaining[-1][1] != data
            if fault == "rollback-error":
                raise OSError("injected rollback error")
            return  # A lost write claimed success. Only final verification catches it.
        write(stream, pos, data)
        if fault == "late-corruption" and len(attempted) == len(RESTORE):
            # Corrupt the first volume after every range passed its own readback.
            stream.seek(LOW)
            stream.write(b"!")

    monkeypatch.setattr(repair, "_write", inject)
    with pytest.raises(OSError) as caught:
        undo.execute(saved.disk, saved.source, saved.proof, saved.token)
    assert attempted == RESTORE[:fail_at] + RESTORE[:fail_at][::-1]
    if omitted is None:
        assert "已回滚" in str(caught.value) and "无法确认已回滚" not in str(caught.value)
    else:
        assert "无法确认已回滚" in str(caught.value)
        assert len(remaining) == 1 and remaining[0][0] == omitted
    _check_still_saved(saved, *remaining)
    _check_rescue(saved)


@pytest.mark.parametrize("fault", ["restore", "rollback"])
def test_undo_rejects_late_damaged_reads(saved, monkeypatch, fault):
    """Neither archive may supply unchecked bytes after its initial verification."""
    write, read, staged_read = repair._write, ZipFile.read, target.Staged.read_at
    attempted, damaged, remaining = [], [], []

    def corrupt(data):
        damaged.append(len(data))
        return bytes([data[0] ^ 1]) + data[1:]

    def archive_read(archive, member, *args, **kwargs):
        data = read(archive, member, *args, **kwargs)
        if fault == "restore" and attempted == RESTORE[:5] and not damaged:
            return corrupt(data)
        return data

    def rollback_read(staged, pos, size):
        data = staged_read(staged, pos, size)
        if remaining and not damaged:
            return corrupt(data)
        return data

    def record(stream, pos, data):
        attempted.append((pos, len(data)))
        write(stream, pos, data)
        if fault == "rollback" and len(attempted) == 5:
            remaining.append((pos, data))
            raise OSError("force rollback")

    with monkeypatch.context() as patch:
        patch.setattr(ZipFile, "read", archive_read)
        patch.setattr(target.Staged, "read_at", rollback_read)
        patch.setattr(repair, "_write", record)
        with pytest.raises(OSError) as caught:
            undo.execute(saved.disk, saved.source, saved.proof, saved.token)
    if fault == "restore":
        assert damaged == [PREFIX] and "无法确认已回滚" not in str(caught.value)
        assert attempted == RESTORE[:5] + RESTORE[:5][::-1]
    else:
        assert damaged == [N] and "无法确认已回滚" in str(caught.value)
        assert attempted == RESTORE[:5] + RESTORE[:4][::-1]
    _check_still_saved(saved, *remaining)
    _check_rescue(saved)


@pytest.mark.parametrize("fault", ["write", "readback", "publish", "flush"])
def test_undo_backup_required_before_writing(saved, monkeypatch, fault):
    stage = target.Staged
    read, publish, flush = stage.read_at, stage.publish, stage.flush
    triggered, attempted = [], []

    def fail_write(staged, block):
        triggered.append("write")
        raise OSError("injected backup failure")

    def corrupt(staged, offset, size):
        data = read(staged, offset, size)
        if not triggered and data and not staged.committed:
            triggered.append("readback")
            return bytes([data[0] ^ 1]) + data[1:]
        return data

    def race(staged, path):
        triggered.append("publish")
        assert saved.backup == path
        with path.open("xb") as stream:
            stream.write(b"keep")
        publish(staged, path)

    def fail_flush(staged):
        if staged.committed:
            triggered.append("flush")
            raise OSError("injected flush failure")
        flush(staged)

    method, replacement = {
        "write": ("write", fail_write), "readback": ("read_at", corrupt),
        "publish": ("publish", race), "flush": ("flush", fail_flush),
    }[fault]
    monkeypatch.setattr(stage, method, replacement)
    monkeypatch.setattr(repair, "_write", lambda _, pos, data: attempted.append(pos))
    with pytest.raises((ValueError, OSError)):
        undo.execute(saved.disk, saved.source, saved.proof, saved.token)
    assert set(triggered) == {fault} and not attempted
    _check_still_saved(saved)
    files = {saved.path, saved.source}
    if fault in ("publish", "flush"):
        files.add(saved.backup)
        if fault == "publish":
            assert saved.backup.read_bytes() == b"keep"
        else:
            _check_rescue(saved)
    assert set(saved.path.parent.iterdir()) == files


def _replace(path):
    """Retain the old file so even an identical replacement has a different ID."""
    original = path.with_name("original-" + path.name)
    path.rename(original)
    shutil.copy2(original, path)
    assert original.stat().st_ino != path.stat().st_ino


@pytest.mark.parametrize("fault", [
    "cancel", "cancel-progress", "cancel-commit", "proof", "no-proof", "token", "occupied",
    "busy-image", "busy-archive", "replace-image", "replace-archive",
    "rename-archive", "corrupt-archive", "fat", "root", "new-data", "other-volume",
    "gap", "last-byte", "gpt",
])
def test_abort_after_preview(saved, monkeypatch, fault):
    stop, attempted = Event(), []
    proof, token = saved.proof, saved.token
    added = []
    busy = nullcontext()
    positions = {
        "fat": LOW + 32*N + 4, "root": HIGH + PREFIX - 1,
        "new-data": HIGH + PREFIX, "other-volume": LOW + 4*MIB,
        "gap": 45*MIB, "last-byte": SIZE - N - 16384 - 1, "gpt": N + 16,
    }
    if fault in positions:
        # A fresh descriptor and the old mtime must not make later data disposable.
        pos = positions[fault]
        info = saved.path.stat()
        with saved.path.open("r+b") as stream:
            data = bytes([image.read_at(stream, pos, 1)[0] ^ 1])
            stream.seek(pos)
            stream.write(data)
        os.utime(saved.path, ns=(info.st_atime_ns, info.st_mtime_ns))
        added.append((pos, data))
    elif fault == "occupied":
        with saved.backup.open("xb") as stream:
            stream.write(b"keep")
    elif fault == "replace-image":
        _replace(saved.path)
    elif fault == "replace-archive":
        _replace(saved.source)
    elif fault == "rename-archive":
        saved.source = saved.source.rename(saved.source.with_name("renamed.odbak"))
    elif fault == "corrupt-archive":
        data = bytearray(saved.source.read_bytes())
        data[len(data)//2] ^= 1
        saved.source.write_bytes(data)
        saved.source_digest = sha256(data).hexdigest()
    elif fault == "proof":
        proof = "0"*64
    elif fault == "no-proof":
        proof = ""
    elif fault == "token":
        token = "0"*64
    elif fault == "cancel":
        stop.set()
    elif fault == "busy-image":
        busy = saved.path.open("rb")
    elif fault == "busy-archive":
        busy = saved.source.open("r+b")

    disk = image.raw_source(saved.path, N)
    files = set(saved.path.parent.iterdir())
    monkeypatch.setattr(repair, "_write", lambda _, pos, data: attempted.append(pos))
    error = CancelledError if fault.startswith("cancel") else (ValueError, OSError)
    with busy, pytest.raises(error):
        undo.execute(
            disk, saved.source, proof, token, cancel=stop,
            progress=(lambda *_: stop.set()) if fault == "cancel-progress" else None,
            committing=stop.set if fault == "cancel-commit" else None,
        )
    assert not attempted and set(saved.path.parent.iterdir()) == files
    if fault == "occupied":
        assert saved.backup.read_bytes() == b"keep"
    _check_still_saved(saved, *added)
