"""Only temporary ordinary files. Check undo against the entire original."""
from concurrent.futures import CancelledError
from hashlib import sha256
from pathlib import Path
from threading import Event

import pytest

from opendisk import gpt_edit as edit, gpt_undo as undo, gpt_snapshot as gps, image
from test_gpt_edit import synthetic, prepare, create, delete, check_tsk, WINDOWS

pytestmark = WINDOWS


def edited(tmp_path, n=512):
    raw = synthetic(n)
    disk, session = prepare(tmp_path, raw)
    ops = [delete(1), create(10, 2, "复用同一槽"), delete(8), create(3, 4)]
    result = edit.save(disk, ops, session.plan(ops).confirmation(disk))
    return raw, image.inspect(disk.path), Path(result["backup_path"]), result["undo_proof"]


def test_reject_guid_moved_to_another_slot(tmp_path):
    disk, session = prepare(tmp_path, synthetic())
    layout = session.original
    table = bytearray(layout.primary[disk.sector:])
    entry = bytearray(table[:128])
    entry[48:56] = bytes(8)
    table[128:256] = entry
    table[:128] = bytes(128)
    moved = edit._rebuild(layout, bytes(table))
    with pytest.raises(ValueError, match="分区项变化"):
        undo._differences(moved, layout)


@pytest.mark.parametrize("n", [512, 4096])
def test_exact_undo(tmp_path, n):
    raw, disk, path, proof = edited(tmp_path, n)
    saved = disk.path.read_bytes()
    assert gps.preflight(disk, path)["status"] == "blocked"
    snap = gps.authorize(disk, path)
    diag = undo.diagnose(disk, snap, limit=2)
    assert diag["next_skip"] == 2 and diag["proof_verified"] is None
    assert "confirmation" not in diag and "backup_path" not in diag
    preview = undo.preflight(disk, path, proof.upper())
    assert preview["changes"] == diag["changes"] + undo.diagnose(disk, snap, skip=2)["changes"]
    assert [row["slot"] for row in preview["changes"]] == [1, 2, 8]
    assert preview["changes"][0]["restore"]["name"] == "同名"
    assert disk.path.read_bytes() == saved and set(tmp_path.iterdir()) == {disk.path, path}
    result = undo.execute(disk, path, proof, preview["confirmation"])
    assert result["verified"] and result["status"] == "saved" and "confirmation" not in result
    data = Path(result["backup_path"]).read_bytes()
    assert result["backup_sha256"] == sha256(data).hexdigest()
    assert gps.Snapshot.decode(data).layout.raw == saved[:2*n+16384] + saved[-16384-n:]
    assert disk.path.read_bytes() == raw
    check_tsk(disk.path, n, [(4, 3), (10, 2)])
    with pytest.raises(ValueError):
        undo.preflight(image.inspect(disk.path), path, proof)


@pytest.mark.parametrize("fault", ["proof", "token", "snapshot", "payload", "edit", "copy",
                                   "cancel", "late_cancel", "exists", "rollback"])
def test_protect_saved_state(tmp_path, monkeypatch, fault):
    raw, disk, path, proof = edited(tmp_path)
    preview = undo.preflight(disk, path, proof)
    target = disk.path
    token = preview["confirmation"]
    stop = Event()
    commit = None
    backup = Path(preview["backup_path"])
    if fault == "proof":
        proof = "0"*64
    elif fault == "token":
        token = "bad"
    elif fault == "copy":
        target = tmp_path/"copy.img"
        target.write_bytes(disk.path.read_bytes())
    elif fault == "snapshot":
        snap = gps.Snapshot.decode(path.read_bytes())
        path.write_bytes(gps.Snapshot(snap.layout, snap.binding, bytes(32)).encode())
    elif fault == "payload":
        with target.open("r+b") as f:
            f.seek(6*edit.MIB)
            f.write(b"changed")
    elif fault == "edit":
        session = edit.begin(disk, local=True)
        ops = [create(1, 1)]
        edit.save(disk, ops, session.plan(ops).confirmation(disk))
    elif fault == "cancel":
        stop.set()
    elif fault == "late_cancel":
        commit = stop.set
    elif fault == "exists":
        backup.write_bytes(b"keep")
    elif fault == "rollback":
        orig = edit.repair._write
        attempts = []

        def fail(f, pos, data):
            attempts.append(pos)
            orig(f, pos, data)
            if len(attempts) == 3:
                raise OSError("injected")

        monkeypatch.setattr(edit.repair, "_write", fail)
    before = target.read_bytes()
    with pytest.raises((ValueError, OSError, CancelledError)) as caught:
        undo.execute(image.inspect(target), path, proof, token, cancel=stop, committing=commit)
    assert target.read_bytes() == before and before != raw
    if fault == "exists":
        assert backup.read_bytes() == b"keep"
    elif fault == "rollback":
        assert "已回滚" in str(caught.value) and attempts == attempts[::-1]
    else:
        assert not backup.exists()
