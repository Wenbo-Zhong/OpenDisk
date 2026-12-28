"""GPT snapshot tests on new synthetic, ordinary files only."""

from concurrent.futures import CancelledError
from hashlib import sha256
import os
from pathlib import Path
from threading import Event
import struct

import pytest

from opendisk import gpt_snapshot as gps, image
from test_gpt_repair import sample, recalc

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Local Windows handles")


def fixture(tmp_path, n=512, blocks=128):
    healthy = sample(n, blocks, damaged=None)
    path, snapshot = tmp_path / "临时 & 盘.img", tmp_path / "初始布局.odgpt"
    path.write_bytes(healthy)
    disk = image.raw_source(path, n)
    saved = gps.backup(disk, snapshot)
    assert saved["status"] == "saved" and saved["partitions"] == 1
    assert saved["snapshot_sha256"] == sha256(snapshot.read_bytes()).hexdigest()
    assert saved["snapshot_bytes"] == len(snapshot.read_bytes()) == 3*n + 32768 + 116
    return path, snapshot, healthy, saved["snapshot_sha256"]


def blank(raw, n):
    data = raw.copy()
    data[n:2*n + 16384] = data[-n - 16384:] = bytes(n + 16384)
    return data


@pytest.mark.parametrize("n", [512, 4096])
@pytest.mark.parametrize("damage", ["blank", "both_arrays", "both_crc", "one_side"])
def test_restore(tmp_path, n, damage):
    path, snapshot, good, digest = fixture(tmp_path, n)
    original = snapshot.read_bytes()
    assert gps.backup(image.inspect(path))["status"] == "healthy"
    assert gps.preflight(image.inspect(path), snapshot)["status"] == "unchanged"
    data = good.copy()
    if damage == "blank":
        data = blank(data, n)
    elif damage == "both_arrays":
        data[2*n+32] ^= 1
        data[-n-16384+16] ^= 1
    else:
        data[n+16] ^= 1
        if damage == "both_crc":
            data[-n+16] ^= 1
    path.write_bytes(data)
    d = image.raw_source(path, n)
    review = gps.preflight(d, snapshot)
    require = damage != "one_side"
    assert review["requires_digest"] == require
    if require:
        assert review["status"] == "blocked" and "confirmation" not in review
        assert "SHA-256" in review["reason"] and not review["writes"]
    assert gps.preflight(d, snapshot, expected_sha256="0"*64)["status"] == "blocked"
    args = dict(expected_sha256=digest.upper()) if require else {}
    plan = gps.preflight(d, snapshot, **args)
    assert plan["status"] == "ready" and plan["payload_verified"]
    if damage == "both_arrays":
        assert [x["fields"] for x in plan["entries"]] == [["first_lba"], ["partition_guid"]]
        assert plan["entries"][0]["saved"]["first_lba"] == 40
    if damage == "blank":
        assert [w["region"] for w in plan["writes"]] == [
            "backup_array", "backup_header", "primary_array", "primary_header"
        ]
    if damage == "both_crc":
        assert plan["regions"][1]["fields"] == ["header_crc"]
    if require:
        with pytest.raises(ValueError, match="确认码"):
            gps.execute(d, snapshot, plan["confirmation"])
    with pytest.raises(ValueError, match="确认码"):
        gps.execute(d, snapshot, "wrong", **args)
    assert path.read_bytes() == data and set(tmp_path.iterdir()) == {path, snapshot}
    result = gps.execute(d, snapshot, plan["confirmation"], **args)
    assert result["status"] == "restored" and "confirmation" not in result
    assert path.read_bytes() == good and snapshot.read_bytes() == original
    assert image.inspect(path).gpt_health["mirror_agreement"] is True
    assert Path(plan["backup_path"]).read_bytes() == data[:2*n + 16384] + data[-n-16384:]
    assert not any(w["offset"] < n for w in result["writes"])


@pytest.mark.parametrize("fault", ["mbr", "payload", "guid", "boundaries", "conflict", "collision"])
def test_conflicting_evidence(tmp_path, fault):
    path, snapshot, good, digest = fixture(tmp_path)
    data = good.copy()
    data[528] ^= 1
    if fault == "mbr":
        data[2] ^= 1
    elif fault == "payload":
        data[40*512] ^= 1
    elif fault == "guid":
        data[-512+56] ^= 1
        recalc(data, len(data)-512)
    elif fault == "boundaries":
        data[512+40] ^= 1
    elif fault == "conflict":
        data[512:1024] = bytes(512)
        data[1024] ^= 1
    else:
        data[1024] ^= 1
        struct.pack_into("<I", data, 512+88, gps.zlib.crc32(data[1024:1024+16384]))
        recalc(data, 512)
    path.write_bytes(data)
    d = image.inspect(path)
    plan = gps.preflight(d, snapshot, expected_sha256=digest)
    assert plan["status"] == "blocked" and not plan["writes"]
    assert "confirmation" not in plan
    with pytest.raises(ValueError):
        gps.execute(d, snapshot, "wrong", expected_sha256=digest)
    assert path.read_bytes() == data and set(tmp_path.iterdir()) == {path, snapshot}


@pytest.mark.parametrize("fault", ["trim", "extra", "header", "checksum", "fake", "bad_gpt"])
def test_untrusted_snapshots(tmp_path, fault):
    path, snapshot, good, digest = fixture(tmp_path)
    data = bytearray(snapshot.read_bytes())
    if fault == "trim":
        data.pop()
    elif fault == "extra":
        data.append(0)
    elif fault == "header":
        data[0] ^= 1
    elif fault == "checksum":
        data[-1] ^= 1
    else:
        pos = gps.PREFIX.size + 512
        data[pos+56] ^= 1
        if fault == "fake":
            recalc(data, pos)
            pos = len(data)-32-512
            data[pos+56] ^= 1
            recalc(data, pos)
        data[-32:] = sha256(data[:-32]).digest()
    snapshot.write_bytes(data)
    damaged = blank(good, 512)
    path.write_bytes(damaged)
    disk = image.raw_source(path)
    if fault == "fake":
        plan = gps.preflight(disk, snapshot, expected_sha256=digest)
        assert plan["status"] == "blocked" and "SHA-256" in plan["reason"]
    else:
        with pytest.raises(ValueError):
            gps.preflight(disk, snapshot, expected_sha256=digest)
    assert path.read_bytes() == damaged


def test_wrong_target_and_input_scope(tmp_path):
    path, snapshot, good, digest = fixture(tmp_path)
    copy = tmp_path / "copy.raw"
    copy.write_bytes(good)
    with pytest.raises(ValueError, match="身份"):
        gps.preflight(image.inspect(copy), snapshot)
    with pytest.raises(ValueError, match="扇区"):
        gps.preflight(image.raw_source(path,4096), snapshot)
    with pytest.raises(ValueError, match="已存在"):
        gps.backup(image.inspect(path), snapshot)
    with pytest.raises(ValueError):
        gps.backup(image.inspect(path), path)
    assert sha256(snapshot.read_bytes()).hexdigest() == digest
    for disk in (
        image.Disk("mock", len(good), "GPT", 512, number=1, path=path),
        image.CandidateDisk("view", len(good), "RAW", 512, path=path),
        None,
    ):
        with pytest.raises(ValueError):
            gps.backup(disk, snapshot)
    path.write_bytes(sample())
    with pytest.raises(ValueError, match="双表|完整"):
        gps.backup(image.inspect(path), tmp_path / "invalid.odgpt")
    assert set(tmp_path.iterdir()) == {path, snapshot, copy}


@pytest.mark.parametrize("change", ["source", "snapshot", "late_backup", "backup_readback"])
def test_revalidate_before_commit(tmp_path, monkeypatch, change):
    path, snapshot, good, digest = fixture(tmp_path)
    damaged = sample()
    path.write_bytes(damaged)
    disk = image.inspect(path)
    plan = gps.preflight(disk, snapshot)
    undo = Path(plan["backup_path"])
    if change == "source":
        damaged[3*512] ^= 1
        path.write_bytes(damaged)
        os.utime(path, ns=(path.stat().st_atime_ns, disk.identity[-1]))
    elif change == "snapshot":
        original = snapshot.rename(tmp_path / "other")
        snapshot.write_bytes(original.read_bytes())
    elif change == "late_backup":
        publish = gps.target.Staged.publish

        def conflict(staged, name):
            undo.write_bytes(b"keep")
            publish(staged, name)
        monkeypatch.setattr(gps.target.Staged, "publish", conflict)
    else:
        def fail(*args):
            raise OSError("verification failed")
        monkeypatch.setattr(gps.target.Staged, "verify", fail)
    with pytest.raises((OSError, ValueError)):
        gps.execute(disk, snapshot, plan["confirmation"])
    assert path.read_bytes() == damaged
    assert (undo.read_bytes() == b"keep") if change == "late_backup" else not undo.exists()
    assert not list(tmp_path.glob(".od-*.tmp"))


@pytest.mark.parametrize("fault", [1, 2, 3, 4, "final", "rollback"])
def test_rollback(tmp_path, fault, monkeypatch):
    path, snapshot, good, digest = fixture(tmp_path)
    damaged = blank(good, 512)
    path.write_bytes(damaged)
    disk = image.raw_source(path)
    plan = gps.preflight(disk, snapshot, expected_sha256=digest)
    write = gps.repair._write
    calls = []

    def inject(stream, offset, data):
        calls.append(offset)
        if len(calls) == fault or (fault == "rollback" and len(calls) in (3, 4)):
            stream.seek(offset)
            stream.write(data[:7])
            raise OSError("partial write")
        write(stream, offset, data)

    monkeypatch.setattr(gps.repair, "_write", inject)
    if fault == "final":
        monkeypatch.setattr(gps.repair, "_plan", lambda *args: gps.repair._Plan(512, len(good), "blocked", "injected"))
    expected = "无法确认已回滚" if fault == "rollback" else "已回滚并逐字节核对"
    with pytest.raises(OSError, match=expected):
        gps.execute(disk, snapshot, plan["confirmation"], expected_sha256=digest)
    assert calls == calls[::-1] and 0 not in calls
    if fault != "rollback":
        assert path.read_bytes() == damaged
    assert Path(plan["backup_path"]).read_bytes() == damaged[:17408] + damaged[-16896:]


def test_cancel_backup(tmp_path):
    path = tmp_path / "disk.raw"
    raw = sample(blocks=4096, damaged=None)
    path.write_bytes(raw)
    stop = Event()
    with pytest.raises(CancelledError):
        gps.backup(image.inspect(path), tmp_path/"cancel.odgpt", cancel=stop,
                   progress=lambda done,total: stop.set())
    assert list(tmp_path.iterdir()) == [path] and path.read_bytes() == raw
