"""Crash and fault tests for single-operation recovery on temporary RAW files."""

from concurrent.futures import CancelledError
from contextlib import nullcontext
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace

import pytest

from opendisk import export_target as target, gpt_repair as repair, image
from test_fat_format import GUID, MIB, SLOT, digest, prepared
from test_gpt_edit import create, delete, synthetic
from test_gpt_init import blank
from test_gpt_repair import WINDOWS

pytestmark = WINDOWS
ROOT = Path(__file__).resolve().parents[1]

# Fail on the last write so every earlier range also needs restoring. The cut
# splits the two checksums of the GPT header, the MBR, or the FAT32 boot sector.
ORDER = {
    "edit": ["backup_array", "backup_header", "primary_array", "primary_header"],
    "init": ["mbr", "backup_header", "primary_header"],
    "format": ["fat1", "fat2", "root", "reserved", "boot"],
}
CRASH = """
import json, os, sys
from opendisk import fat_format, gpt_edit, gpt_init, gpt_repair, image

path, op, params, stop, cut, token, sector = sys.argv[1:]
disk = image.raw_source(path, int(sector))
write = gpt_repair._write
number = 0

def interrupt(stream, pos, data):
    global number
    number += 1
    if number == int(stop):
        n = int(cut)
        old = image.read_at(stream, pos, len(data))
        assert old[:n] != data[:n] and old[n:] != data[n:]
        write(stream, pos, data[:n])
        os._exit(77)
    write(stream, pos, data)

gpt_repair._write = interrupt
if op == "edit":
    ops = json.loads(params)
    plan = gpt_edit.begin(disk, local=True).plan(ops)
    gpt_edit.save(disk, ops, plan.confirmation(disk))
elif op == "init":
    gpt_init.execute(disk, gpt_init.preflight(disk)["confirmation"])
elif op == "format":
    args = json.loads(params)
    plan = fat_format.preflight(disk, *args)
    fat_format.execute(disk, *args, plan["confirmation"])
elif op == "recover":
    from opendisk import single_recovery
    single_recovery.execute(disk, params, token)
else:
    raise AssertionError(op)
"""


def crash(path, op, params, stop, cut, token="", *, sector=512):
    child = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", "-c", CRASH,
         str(path), op, str(params), str(stop), str(cut), token, str(sector)],
        cwd=ROOT, capture_output=True, timeout=90,
    )
    assert child.returncode == 77, child.stderr.decode("utf8", "replace")
    return image.raw_source(path, sector)


def metadata(path, op, source):
    with path.open("rb") as f:
        if op == "format":
            return image.read_at(f, MIB, source.stat().st_size)
        f.seek(-512-16384, os.SEEK_END)
        backup = f.read()
        return image.read_at(f, 0, 1024+16384) + backup


@pytest.fixture
def torn(op, monkeypatch):
    from opendisk import single_recovery as recovery

    with TemporaryDirectory() as private, TemporaryDirectory() as temp:
        monkeypatch.setenv("LOCALAPPDATA", private)
        folder = Path(temp)
        if op == "edit":
            path = folder / "edit.img"
            path.write_bytes(synthetic())
            args, cut = [delete(), create(3, 5)], 24
        elif op == "init":
            path = blank(folder).path
            args, cut = [], 462
        else:
            path = prepared(folder).path
            args, cut = [SLOT, GUID, "RECOVER"], 256
        original = digest(path)
        disk = crash(path, op, json.dumps(args), len(ORDER[op]), cut)
        source, = folder.glob("*.odgpt" if op == "edit" else "*.bak")
        before = {p: digest(p) for p in folder.iterdir()}
        assert before[path] != original
        plan = recovery.preflight(disk, source)
        assert plan["status"] == "ready", plan["reason"]
        assert plan["direction"] == "save" and plan["operation"] == op
        assert plan["journal_verified"] and plan["payload_verified"]
        assert [r["state"] for r in plan["regions"]].count("partial") == 1
        assert [r["region"] for r in plan["writes"]] == ORDER[op]
        assert before == {p: digest(p) for p in folder.iterdir()}
        yield SimpleNamespace(
            op=op, path=path, disk=disk, source=source, recovery=recovery,
            writes=[(w["offset"], w["length"]) for w in plan["writes"]],
            rescue=Path(plan["backup_path"]), token=plan["confirmation"],
            original=original, torn=before[path], backup=before[source],
            raw=metadata(path, op, source),
        )


def check_backups(case):
    assert digest(case.source) == case.backup
    assert case.rescue.read_bytes() == case.raw


def retry(case):
    disk = image.raw_source(case.path, 512)
    plan = case.recovery.preflight(disk, case.source)
    assert plan["status"] == "ready", plan["reason"]
    assert plan["confirmation"] != case.token and Path(plan["backup_path"]) != case.rescue
    before = {p: digest(p) for p in case.path.parent.iterdir()}
    with pytest.raises((OSError, ValueError)):
        case.recovery.execute(disk, case.source, case.token)
    assert before == {p: digest(p) for p in case.path.parent.iterdir()}
    current = metadata(case.path, case.op, case.source)
    result = case.recovery.execute(disk, case.source, plan["confirmation"])
    assert result["verified"] and result["status"] == "saved"
    assert Path(result["backup_path"]).read_bytes() == current
    assert digest(case.path) == case.original
    check_backups(case)


@pytest.mark.parametrize("op, fault", [
    (op, fault) for op, steps in ORDER.items()
    for fault in [*range(1, len(steps)+1), "late-corruption", "lost-rollback", "rollback-error"]
])
def test_recovery_rollback(torn, monkeypatch, fault):
    case = torn
    write = repair._write
    attempted = []
    count = fault if type(fault) is int else len(case.writes)
    lost = fault in ("lost-rollback", "rollback-error")
    if lost:
        expected = bytearray(case.path.read_bytes())

    def inject(stream, pos, data):
        attempted.append((pos, len(data)))
        if len(attempted) == 1:
            assert case.rescue.is_file()
        if len(attempted) == fault:
            # GPT differences can start near the end of a sector or array.
            current = image.read_at(stream, pos, len(data))
            first = next(i for i, b in enumerate(data) if b != current[i])
            write(stream, pos, data[:first+1])
            raise OSError("short recovery write")
        if lost and len(attempted) == count+1:
            if fault == "rollback-error":
                raise OSError("rollback failed")
            return
        write(stream, pos, data)
        if len(attempted) == count:
            if lost:
                expected[pos:pos+len(data)] = data
                raise OSError("force rollback")
            if fault == "late-corruption":
                start = case.writes[0][0]
                write(stream, start, bytes([image.read_at(stream, start, 1)[0] ^ 1]))

    monkeypatch.setattr(repair, "_write", inject)
    with pytest.raises(OSError) as caught:
        case.recovery.execute(case.disk, case.source, case.token)
    assert attempted == case.writes[:count] + case.writes[:count][::-1]
    if lost:
        assert "无法确认" in str(caught.value)
        assert digest(case.path) == sha256(expected).digest() != case.torn
    else:
        assert "已回滚" in str(caught.value) and "无法确认" not in str(caught.value)
        assert digest(case.path) == case.torn
    check_backups(case)


@pytest.mark.parametrize("op, stop, cut", [
    ("edit", 1, 256), ("init", 1, 454), ("format", 1, 512),
    ("edit", 3, 256), ("format", 5, 128),
])
def test_second_crash(torn, stop, cut):
    case = torn
    crash(case.path, "recover", case.source, stop, cut, case.token)
    check_backups(case)
    assert digest(case.path) not in (case.torn, case.original)
    retry(case)


@pytest.mark.parametrize("op, count", [("init", 0), ("edit", 2), ("format", 5)])
def test_journal_failure_then_retry(torn, monkeypatch, count):
    from opendisk import recovery_log

    case = torn
    write = repair._write
    attempted, triggered = [], []
    method = "verified" if count == len(case.writes) else "intent"
    original = getattr(recovery_log._Journal, method)

    def fail_once(log, *args):
        if len(attempted) == count and not triggered:
            triggered.append(method)
            raise OSError("log failure")
        return original(log, *args)

    def record(stream, pos, data):
        attempted.append((pos, len(data)))
        write(stream, pos, data)

    with monkeypatch.context() as patch:
        patch.setattr(recovery_log._Journal, method, fail_once)
        patch.setattr(repair, "_write", record)
        with pytest.raises(OSError):
            case.recovery.execute(case.disk, case.source, case.token)
    assert triggered == [method]
    assert attempted == case.writes[:count] + case.writes[:count][::-1]
    assert digest(case.path) == case.torn
    check_backups(case)
    retry(case)


@pytest.mark.parametrize("op", ORDER)
@pytest.mark.parametrize("fault", ["write", "readback", "publish", "flush"])
def test_rescue_failure(torn, monkeypatch, fault):
    case = torn
    attempted, triggered = [], []
    stage = target.Staged
    read, publish, flush = stage.read_at, stage.publish, stage.flush

    def fail_write(self, data):
        triggered.append("write")
        raise OSError("injected backup failure")

    def corrupt(self, pos, length):
        block = read(self, pos, length)
        triggered.append("readback")
        return bytes([block[0] ^ 1]) + block[1:]

    def race(self, path):
        assert path == case.rescue
        triggered.append("publish")
        with path.open("xb") as f:
            f.write(b"keep")
        publish(self, path)

    def fail_flush(self):
        if self.committed:
            triggered.append("flush")
            raise OSError("post-publication failure")
        flush(self)

    method, replacement = {
        "write": ("write", fail_write), "readback": ("read_at", corrupt),
        "publish": ("publish", race), "flush": ("flush", fail_flush),
    }[fault]
    with monkeypatch.context() as patch:
        patch.setattr(stage, method, replacement)
        patch.setattr(repair, "_write", lambda _, pos, data: attempted.append(pos))
        with pytest.raises((OSError, ValueError)):
            case.recovery.execute(case.disk, case.source, case.token)
    assert set(triggered) == {fault} and not attempted
    assert digest(case.path) == case.torn and digest(case.source) == case.backup
    assert not list(case.path.parent.glob(".od-*.tmp"))
    if fault == "publish":
        assert case.rescue.read_bytes() == b"keep"
    elif fault == "flush":
        check_backups(case)
        retry(case)
    else:
        assert not case.rescue.exists()


@pytest.mark.parametrize("op", ORDER)
@pytest.mark.parametrize("fault", [
    "replace-source", "busy-image", "busy-source", "occupied", "metadata", "cancel-commit",
])
def test_recovery_rechecks_inputs(torn, monkeypatch, fault):
    case = torn
    stop = Event()
    busy = nullcontext()
    if fault == "replace-source":
        old = case.source.rename(case.source.with_name("previous"))
        shutil.copy2(old, case.source)
        assert old.stat().st_ino != case.source.stat().st_ino
    elif fault == "busy-image":
        busy = case.path.open("rb")
    elif fault == "busy-source":
        busy = case.source.open("r+b")
    elif fault == "occupied":
        with case.rescue.open("xb") as f:
            f.write(b"keep")
    elif fault == "metadata":
        stat = case.path.stat()
        pos = case.writes[0][0]
        with case.path.open("r+b") as f:
            change = bytes([image.read_at(f, pos, 1)[0] ^ 1])
            f.seek(pos)
            f.write(change)
        os.utime(case.path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    disk = image.raw_source(case.path, 512)
    before = {p: digest(p) for p in case.path.parent.iterdir()}
    attempted = []
    monkeypatch.setattr(repair, "_write", lambda _, pos, data: attempted.append(pos))
    error = CancelledError if fault == "cancel-commit" else (ValueError, OSError)
    with busy, pytest.raises(error):
        case.recovery.execute(
            disk, case.source, case.token, cancel=stop,
            committing=stop.set if fault == "cancel-commit" else None,
        )
    assert not attempted and before == {p: digest(p) for p in case.path.parent.iterdir()}
