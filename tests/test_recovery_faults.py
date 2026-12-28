"""Faults while recovering a real interrupted save. Disposable local files only."""
from concurrent.futures import CancelledError
from contextlib import contextmanager, nullcontext
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from threading import Event
from types import SimpleNamespace
from zipfile import ZipFile

import pytest

from opendisk import export_target as target, gpt_recovery as recovery
from opendisk import gpt_repair as repair, image
from test_gpt_batch_faults import (
    HIGH, LOW, MIB, N, PREFIX, SIZE, WRITES, _check_backup, _check_image, batch,
)
from test_gpt_repair import WINDOWS

pytestmark = WINDOWS
ROOT = Path(__file__).resolve().parents[1]

# Exit without unwinding the application's rollback handler. The final write is
# the second volume's boot sector. Both GPT copies and the other volume already
# passed all per-write checks.
INTERRUPT = """
import json, os, sys
from pathlib import Path
from opendisk import gpt_edit, gpt_repair, image

disk = image.raw_source(Path(sys.argv[1]), 512)
write = gpt_repair._write
calls = []
def crash(stream, pos, data):
    calls.append(pos)
    if len(calls) == 14:
        assert pos == 1 << 20 and len(data) == 512
        stream.seek(pos)
        written = stream.write(data[:256])
        assert written == 256
        stream.flush()
        os.fsync(stream.fileno())
        os._exit(71)
    write(stream, pos, data)

gpt_repair._write = crash
gpt_edit.save(disk, json.loads(sys.argv[2]), sys.argv[3])
"""


@pytest.fixture
def interrupted(batch, tmp_path, monkeypatch):
    local = tmp_path / "private"
    local.mkdir()
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    path = batch.disk.path
    child = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", "-c", INTERRUPT, str(path),
         json.dumps(batch.ops), batch.token],
        cwd=ROOT, capture_output=True, timeout=90,
    )
    assert child.returncode == 71, child.stderr.decode("utf8", "replace")
    _check_backup(batch)
    with path.open("rb") as stream:
        ranges = [(pos, image.read_at(stream, pos, length)) for pos, length in WRITES]
    assert ranges[-1][1][:256] != batch.low[:256]
    assert ranges[-1][1][256:] == batch.low[256:N]
    _check_image(batch, *ranges)
    disk = image.raw_source(path, N)
    plan = recovery.preflight(disk, batch.backup)
    assert plan["status"] == "ready", plan["reason"]
    assert plan["journal_verified"] and plan["payload_verified"]
    assert plan["direction"] == "save"
    assert [r["offset"] for r in plan["regions"] if r["state"] == "partial"] == [LOW]
    writes = [(r["offset"], r["length"]) for r in plan["writes"]]
    assert sorted(writes) == sorted(WRITES)
    assert plan["write_bytes"] == sum(length for _, length in writes)
    rescue = Path(plan["backup_path"])
    assert rescue.parent == path.parent and rescue != batch.backup
    assert set(path.parent.iterdir()) == {path, batch.backup}
    return SimpleNamespace(
        original=batch, path=path, disk=disk, source=batch.backup, rescue=rescue,
        token=plan["confirmation"], ranges=ranges, writes=writes,
        source_digest=sha256(batch.backup.read_bytes()).digest(),
    )


def _check_rescue(case):
    """Ensure the rescue archive contains the interrupted state, including the tear."""
    assert sha256(case.source.read_bytes()).digest() == case.source_digest
    assert set(case.path.parent.iterdir()) == {case.path, case.source, case.rescue}
    with ZipFile(case.rescue) as archive:
        assert archive.testzip() is None
        assert archive.read("gpt.bin") == case.original.plan.layout.raw
        for slot, start in [(1, HIGH), (8, LOW)]:
            prefix = b"".join(data for pos, data in sorted(case.ranges)
                              if start <= pos < start+PREFIX)
            assert len(prefix) == PREFIX
            assert archive.read(f"fat32-{slot}.bin") == prefix


@pytest.mark.parametrize("fault", [
    *range(1, 15), "late-corruption", "rollback-error", "lost-fat", "lost-gpt",
])
def test_recovery_write_failure(interrupted, monkeypatch, fault):
    case = interrupted
    write = repair._write
    attempted, remaining = [], []
    count = fault if type(fault) is int else len(case.writes)
    skipped = {"lost-fat": HIGH + 32*N, "lost-gpt": 2*N, "rollback-error": LOW}.get(fault)

    def inject(stream, pos, data):
        attempted.append((pos, len(data)))
        if len(attempted) == 1:
            assert case.rescue.is_file()
        if len(attempted) == fault:
            half = len(data)//2
            assert image.read_at(stream, pos, half) != data[:half]
            stream.seek(pos)
            assert stream.write(data[:half]) == half
            stream.flush()
            os.fsync(stream.fileno())
            raise OSError("injected short recovery write")
        if len(attempted) > count and pos == skipped:
            remaining.append((pos, image.read_at(stream, pos, len(data))))
            assert remaining[-1][1] != data
            if fault == "rollback-error":
                raise OSError("injected rollback failure")
            return  # Silent lost write. The final verification must detect it.
        write(stream, pos, data)
        if len(attempted) == len(case.writes) and type(fault) is str:
            if fault == "late-corruption":
                stream.seek(HIGH)
                stream.write(b"!")
            else:
                raise OSError("force rollback")

    monkeypatch.setattr(repair, "_write", inject)
    with pytest.raises(OSError) as caught:
        recovery.execute(case.disk, case.source, case.token)
    assert attempted == case.writes[:count] + case.writes[:count][::-1]
    if skipped is None:
        assert "已回滚" in str(caught.value) and "无法确认" not in str(caught.value)
    else:
        assert len(remaining) == 1 and "无法确认" in str(caught.value)
    _check_image(case.original, *case.ranges, *remaining)
    _check_rescue(case)


@pytest.mark.parametrize("fault", ["write", "readback", "publish", "flush"])
def test_recovery_needs_verified_rescue(interrupted, monkeypatch, fault):
    case = interrupted
    attempted, triggered = [], []
    stage = target.stage

    @contextmanager
    def inject(folder, *, readable=False):
        with stage(folder, readable=readable) as output:
            # Only touch the new rescue archive beside the image.
            if folder == case.path.parent:
                read, publish, flush = output.read_at, output.publish, output.flush

                def fail_write(block):
                    triggered.append("write")
                    raise OSError("injected rescue backup failure")

                def corrupt(pos, size):
                    data = read(pos, size)
                    if data and not triggered:
                        triggered.append("readback")
                        return bytes([data[0] ^ 1]) + data[1:]
                    return data

                def race(path):
                    assert path == case.rescue
                    triggered.append("publish")
                    with path.open("xb") as f:
                        f.write(b"keep")
                    publish(path)

                def fail_flush():
                    if output.committed:
                        triggered.append("flush")
                        raise OSError("injected post-publication flush failure")
                    flush()

                method, replacement = {
                    "write": ("write", fail_write), "readback": ("read_at", corrupt),
                    "publish": ("publish", race), "flush": ("flush", fail_flush),
                }[fault]
                monkeypatch.setattr(output, method, replacement)
            yield output

    monkeypatch.setattr(target, "stage", inject)
    monkeypatch.setattr(repair, "_write", lambda _, pos, data: attempted.append(pos))
    with pytest.raises((OSError, ValueError)):
        recovery.execute(case.disk, case.source, case.token)
    assert set(triggered) == {fault} and not attempted
    assert sha256(case.source.read_bytes()).digest() == case.source_digest
    files = {case.path, case.source}
    if fault in ("publish", "flush"):
        files.add(case.rescue)
        if fault == "publish":
            assert case.rescue.read_bytes() == b"keep"
        else:
            _check_rescue(case)
    assert set(case.path.parent.iterdir()) == files
    _check_image(case.original, *case.ranges)


@pytest.mark.parametrize("fault", [
    "cancel", "cancel-progress", "cancel-commit", "token", "occupied",
    "busy-image", "busy-archive", "replace-image", "replace-archive",
    "rename-archive", "corrupt-archive", "gpt", "fat", "boot", "new-data",
    "gap", "last-byte",
])
def test_recovery_rechecks_preview(interrupted, monkeypatch, fault):
    case = interrupted
    cancel = Event()
    attempted, added = [], []
    busy = nullcontext()
    positions = {
        "gpt": N+16, "fat": LOW+32*N+4, "boot": LOW+N-1,
        "new-data": HIGH+PREFIX, "gap": 45*MIB, "last-byte": SIZE-N-16384-1,
    }
    if fault in positions:
        stat = case.path.stat()
        pos = positions[fault]
        with case.path.open("r+b") as f:
            data = bytes([image.read_at(f, pos, 1)[0] ^ 1])
            f.seek(pos)
            f.write(data)
        os.utime(case.path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        added.append((pos, data))
    elif fault == "occupied":
        with case.rescue.open("xb") as f:
            f.write(b"keep")
    elif fault in ("replace-image", "replace-archive"):
        path = case.path if fault == "replace-image" else case.source
        original = path.rename(path.with_name("old-" + path.name))
        shutil.copy2(original, path)
        assert original.stat().st_ino != path.stat().st_ino
    elif fault == "rename-archive":
        case.source = case.source.rename(case.source.with_name("other.odbak"))
    elif fault == "corrupt-archive":
        data = bytearray(case.source.read_bytes())
        data[len(data)//2] ^= 1
        case.source.write_bytes(data)
    elif fault == "busy-image":
        busy = case.path.open("rb")
    elif fault == "busy-archive":
        busy = case.source.open("r+b")
    elif fault == "cancel":
        cancel.set()
    elif fault == "token":
        case.token = "0"*64
    files = set(case.path.parent.iterdir())
    archive_digest = sha256(case.source.read_bytes()).digest()
    disk = image.raw_source(case.path, N)
    monkeypatch.setattr(repair, "_write", lambda _, pos, data: attempted.append(pos))
    error = CancelledError if fault.startswith("cancel") else (OSError, ValueError)
    with busy, pytest.raises(error):
        recovery.execute(
            disk, case.source, case.token, cancel=cancel,
            progress=(lambda *_: cancel.set()) if fault == "cancel-progress" else None,
            committing=cancel.set if fault == "cancel-commit" else None,
        )
    assert not attempted and set(case.path.parent.iterdir()) == files
    assert sha256(case.source.read_bytes()).digest() == archive_digest
    if fault == "occupied":
        assert case.rescue.read_bytes() == b"keep"
    _check_image(case.original, *case.ranges, *added)


@pytest.mark.parametrize("count", [0, 7, 14], ids=["first-intent", "later-intent", "verified"])
def test_recovery_log_failure_then_retry(interrupted, monkeypatch, count):
    """A failed intent must not authorize its write. A failed finish must roll back."""
    from opendisk import recovery_log

    case = interrupted
    method = "verified" if count == len(case.writes) else "intent"
    original = getattr(recovery_log._Journal, method)
    write = repair._write
    attempted, failed = [], []

    def fail_once(log, *args, **kwargs):
        if not failed and len(attempted) == count:
            failed.append(count)
            raise OSError("injected log failure")
        return original(log, *args, **kwargs)

    def record(stream, pos, data):
        attempted.append((pos, len(data)))
        write(stream, pos, data)

    with monkeypatch.context() as patch:
        patch.setattr(recovery_log._Journal, method, fail_once)
        patch.setattr(repair, "_write", record)
        with pytest.raises(OSError):
            recovery.execute(case.disk, case.source, case.token)
        assert failed == [count]
        assert attempted == case.writes[:count] + case.writes[:count][::-1]
    _check_image(case.original, *case.ranges)
    _check_rescue(case)
    old_rescue = sha256(case.rescue.read_bytes()).digest()

    disk = image.raw_source(case.path, N)
    retry = recovery.preflight(disk, case.source)
    assert retry["status"] == "ready", retry["reason"]
    assert retry["confirmation"] != case.token
    assert Path(retry["backup_path"]) != case.rescue
    with pytest.raises((ValueError, OSError)):
        recovery.execute(disk, case.source, case.token)
    _check_image(case.original, *case.ranges)
    _check_rescue(case)
    result = recovery.execute(disk, case.source, retry["confirmation"])
    assert result["verified"] and result["status"] == "saved"
    _check_image(case.original)
    assert sha256(case.source.read_bytes()).digest() == case.source_digest
    assert sha256(case.rescue.read_bytes()).digest() == old_rescue
