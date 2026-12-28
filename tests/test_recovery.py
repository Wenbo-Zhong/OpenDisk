"""Forced termination on temporary RAW files, never user files or devices."""
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from zipfile import ZipFile

import pytest

from opendisk import gpt_batch_undo, gpt_edit, gpt_recovery as recovery, gpt_repair, image, recovery_log
from test_fat_format import SLOT, MIB, digest, prepared
from test_gpt_batch_interfaces import EXISTING, batch
from test_gpt_repair import WINDOWS

pytestmark = WINDOWS
ROOT = Path(__file__).resolve().parents[1]
CRASH = """
from opendisk import gpt_edit, gpt_repair, gpt_batch_undo, gpt_recovery, image, recovery_log
import sys, os, json
action, path, n, param, proof, stop, fraction = sys.argv[1:]
n, stop, fraction = int(n), int(stop), int(fraction)
disk = image.raw_source(path, n)
write = gpt_repair._write
number = 0
def die(stream, pos, data):
    global number
    number += 1
    if number == stop:
        if fraction:
            write(stream, pos, data[:len(data)//fraction])
        os._exit(80)
    write(stream, pos, data)

def no_intent(*args, **kwargs):
    os._exit(80)

if stop == -1:
    recovery_log.record = no_intent
elif stop == 0:
    recovery_log._Journal.intent = no_intent
gpt_repair._write = die
if action == 'save':
    ops = json.loads(param)
    plan = gpt_edit.begin(disk, local=True).plan(ops)
    gpt_edit.save(disk, ops, plan.confirmation(disk))
elif action == 'undo':
    plan = gpt_batch_undo.preflight(disk, param, proof)
    gpt_batch_undo.execute(disk, param, proof, plan['confirmation'])
elif action == 'recovery':
    plan = gpt_recovery.preflight(disk, param)
    gpt_recovery.execute(disk, param, plan['confirmation'])
else:
    raise ValueError(action)
"""


def interrupt(disk, action, param, stop, fraction=2, proof=""):
    p = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", "-c", CRASH, action, str(disk.path), str(disk.sector),
         str(param), proof, str(stop), str(fraction)],
        cwd=ROOT, capture_output=True, timeout=120,
    )
    assert p.returncode == 80, p.stderr
    return image.raw_source(disk.path, disk.sector)


@pytest.fixture
def folder(monkeypatch):
    with TemporaryDirectory() as temp, TemporaryDirectory() as local:
        monkeypatch.setenv("LOCALAPPDATA", local)
        yield Path(temp)


def review(disk, archive):
    files = {p: digest(p) for p in disk.path.parent.iterdir()}
    plan = recovery.preflight(disk, archive)
    assert files == {p: digest(p) for p in disk.path.parent.iterdir()}
    assert plan["snapshot_sha256"] == files[archive].hex()
    assert plan["status"] == "ready", plan["reason"]
    assert plan["payload_verified"] and plan["journal_verified"]
    assert plan["write_bytes"] == sum(w["length"] for w in plan["writes"])
    diffs = [r for r in plan["regions"] if r["state"] not in ("original", "same")]
    assert {w["offset"] for w in plan["writes"]} == {w["offset"] for w in diffs}
    return plan


def restore(disk, archive, before, direction="save"):
    plan = review(disk, archive)
    assert plan["direction"] == direction
    result = recovery.execute(disk, archive, plan["confirmation"])
    assert result["verified"] and result["status"] == "saved"
    assert result["writes"] == plan["writes"]
    assert digest(disk.path) == before and digest(archive).hex() == plan["snapshot_sha256"]
    assert digest(Path(result["backup_path"])).hex() == result["backup_sha256"]
    disk = image.inspect(disk.path, disk.sector)
    assert disk.gpt_health["mirror_agreement"]
    report = recovery.preflight(disk, archive)
    assert report["status"] == "original" and not report["writes"] and "confirmation" not in report
    with pytest.raises(ValueError):
        recovery.execute(disk, archive, plan["confirmation"])


@pytest.mark.parametrize("stop", range(1, 10))
def test_save_interruption(folder, stop):
    disk = prepared(folder)
    before = digest(disk.path)
    disk = interrupt(disk, "save", json.dumps(batch()), stop)
    archive, = folder.glob("*.odbak")
    restore(disk, archive, before)


@pytest.mark.parametrize("stop", [1, 5, 7])
def test_undo_interruption(folder, stop):
    disk = prepared(folder)
    before = digest(disk.path)
    ops = batch()
    plan = gpt_edit.begin(disk, local=True).plan(ops)
    saved = gpt_edit.save(disk, ops, plan.confirmation(disk))
    archive = Path(saved["backup_path"])
    intact = recovery.preflight(image.inspect(disk.path), archive)
    assert intact["status"] == "completed" and not intact["writes"]
    assert "confirmation" not in intact
    disk = interrupt(disk, "undo", archive, stop, proof=saved["undo_proof"])
    restore(disk, archive, before, direction="undo")


@pytest.mark.parametrize("stop, fraction", [(-1, 0), (0, 0), (1, 0), (1, 4), (2, 2)])
def test_recovery_interrupted_again(folder, stop, fraction):
    disk = prepared(folder)
    before = digest(disk.path)
    disk = interrupt(disk, "save", json.dumps(batch()), 5)
    archive, = folder.glob("*.odbak")
    first = review(disk, archive)
    disk = interrupt(disk, "recovery", archive, stop, fraction)
    prior = Path(first["backup_path"])
    preserved = digest(prior)
    with pytest.raises(ValueError):
        recovery.execute(disk, archive, first["confirmation"])
    restore(disk, archive, before, direction="save" if stop == -1 else "recovery")
    assert digest(prior) == preserved


@pytest.mark.parametrize("direction", ["save", "undo"])
def test_clean_rollback_seals_log(folder, monkeypatch, direction):
    disk = prepared(folder)
    ops = batch()
    plan = gpt_edit.begin(disk, local=True).plan(ops)
    archive = plan.backup_path(disk)
    if direction == "undo":
        proof = gpt_edit.save(disk, ops, plan.confirmation(disk))["undo_proof"]
        disk = image.inspect(disk.path)
        token = gpt_batch_undo.preflight(disk, archive, proof)["confirmation"]
    before = digest(disk.path)
    write = gpt_repair._write
    attempts = []

    def fail(stream, pos, data):
        write(stream, pos, data)
        attempts.append((pos, data))
        if len(attempts) == 2:
            raise OSError("simulated failure")

    monkeypatch.setattr(gpt_repair, "_write", fail)
    with pytest.raises(OSError, match="已回滚"):
        if direction == "save":
            gpt_edit.save(disk, ops, plan.confirmation(disk))
        else:
            gpt_batch_undo.execute(disk, archive, proof, token)
    assert len(attempts) == 4 and digest(disk.path) == before
    assert not recovery_log.read(disk, digest(archive).hex()).active
    # Even a later change matching a previously attempted write is unrelated.
    with disk.path.open("r+b") as stream:
        write(stream, *attempts[0])
    report = recovery.preflight(image.raw_source(disk.path, 512), archive)
    assert report["status"] == "blocked" and "confirmation" not in report


@pytest.mark.parametrize("issue", ["unknown", "non-prefix", "early", "future", "log", "truncated", "sealed"])
def test_unknown_or_changed_states_block_writes(folder, issue):
    disk = prepared(folder)
    disk = interrupt(disk, "save", json.dumps(batch()), 5)
    archive, = folder.glob("*.odbak")
    previous = review(disk, archive)
    with ZipFile(archive) as z:
        slot = next(r["slot"] for r in previous["regions"] if r["region"] == "fat1")
        old = z.read(f"fat32-{slot}.bin")
    log, = Path(os.environ["LOCALAPPDATA"]).rglob("*.odlog")
    if issue == "log":
        raw = log.read_bytes()
        log.write_bytes(raw[:-2] + b"?\n")
    elif issue == "truncated":
        log.write_bytes(log.read_bytes()[:-12])
    elif issue == "sealed":
        # Complete the batch elsewhere by setting a log's final flag, without
        # providing any authorization to overwrite the mixed disk state.
        state = recovery_log.read(disk, previous["snapshot_sha256"])
        with log.open("r+b") as f:
            recovery_log._Journal(f, None, bytes.fromhex(state.token), state.direction).verified()
    else:
        with disk.path.open("r+b") as f:
            if issue == "early":
                # Restore an earlier range with entirely recognized bytes.
                with ZipFile(archive) as z:
                    data = z.read("gpt.bin")
                f.seek(512)
                f.write(data[512:1024])
            elif issue == "future":
                # Change a later range by writing a plausible zero-filled root.
                f.seek(next(r["offset"] for r in previous["regions"] if r["region"] == "root"))
                f.write(bytes(512))
            else:
                f.seek(MIB + 32*512 + 200)
                f.write(b"!" if issue == "unknown" else old[32*512+200:32*512+201])
    disk = image.raw_source(disk.path, 512)
    before = digest(disk.path)
    files = set(folder.iterdir())
    result = recovery.preflight(disk, archive)
    assert result["status"] == "blocked" and "confirmation" not in result
    assert not result["writes"] and not result["write_bytes"]
    with pytest.raises(ValueError):
        recovery.execute(disk, archive, previous["confirmation"])
    assert digest(disk.path) == before and set(folder.iterdir()) == files


def test_only_format_no_gpt_write(folder):
    disk = prepared(folder)
    before = digest(disk.path)
    disk = interrupt(disk, "save", json.dumps([EXISTING]), 2)
    archive, = folder.glob("*.odbak")
    plan = review(disk, archive)
    assert all(r["state"] == "same" for r in plan["regions"] if not r["slot"])
    assert all(w["slot"] == SLOT for w in plan["writes"])
    restore(disk, archive, before)


def test_long_profile_and_truncated_name_cannot_alias_log(folder, monkeypatch):
    profile = Path(os.environ["LOCALAPPDATA"])
    # An unshortened SHA-256 filename here would exceed MAX_PATH.
    profile /= "t" * (190 - len(str(profile)))
    profile.mkdir()
    monkeypatch.setenv("LOCALAPPDATA", str(profile))
    disk = prepared(folder)
    disk = interrupt(disk, "save", json.dumps(batch()), 5)
    archive, = folder.glob("*.odbak")
    result = review(disk, archive)
    digest_hex = result["snapshot_sha256"]
    wrong = digest_hex[:-1] + ("1" if digest_hex[-1] != "1" else "2")
    assert recovery_log._path(digest_hex) == recovery_log._path(wrong)
    with pytest.raises(ValueError):
        recovery_log.read(disk, wrong)
