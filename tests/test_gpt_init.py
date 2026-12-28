"""Only new ordinary synthetic files. No device enumeration or block handles."""

from concurrent.futures import CancelledError
from hashlib import sha256
import os
from pathlib import Path
import struct
from threading import Event
from types import SimpleNamespace
from uuid import UUID
import zlib

import pytest

from opendisk import gpt_edit, gpt_init as init, image
from test_gpt_repair import WINDOWS
from test_gpt_edit import check_tsk


def blank(tmp_path, n=512, size=3 << 20, filename="临时 全零.img"):
    path = tmp_path / filename
    path.write_bytes(bytes(size))
    return image.raw_source(path, n)


@pytest.mark.parametrize("n", [512, 4096])
@pytest.mark.parametrize("where", ["blank", "head", "middle", "end"])
def test_bounded_diagnosis(tmp_path, monkeypatch, n, where):
    disk = blank(tmp_path, n)
    if where != "blank":
        offset = {"head": 0, "middle": disk.size // 2, "end": disk.size - 1}[where]
        with disk.path.open("r+b") as f:
            f.seek(offset)
            f.write(b"X")
        disk = image.raw_source(disk.path, n)
    before = disk.path.read_bytes()
    calls = []
    read_at = image.read_at

    def track(stream, offset, size):
        calls.append((offset, size))
        return read_at(stream, offset, size)

    monkeypatch.setattr(image, "read_at", track)
    report = init.diagnose(disk)
    possible = where in ("blank", "middle")
    assert report["status"] == ("possible" if possible else "blocked")
    assert report["zero_verified"] is (None if possible else False)
    assert report["checked_bytes"] == 3*n + 32768
    assert calls == [(0, n), (n, n + 16384), (disk.size - n - 16384, n + 16384)]
    assert not {"confirmation", "backup_path", "writes", "disk_guid"} & report.keys()
    assert str(tmp_path) not in str(report)
    assert disk.path.read_bytes() == before and list(tmp_path.iterdir()) == [disk.path]


@WINDOWS
@pytest.mark.parametrize("n", [512, 4096])
@pytest.mark.parametrize("minimum", [True, False])
def test_initialize_and_edit(tmp_path, n, minimum):
    size = 4*n + 32768 if minimum else 4 << 20
    disk = blank(tmp_path, n, size)
    values = []
    plan = init.preflight(disk, progress=lambda done, total: values.append((done, total)))
    assert values[-1] == (size, size) and values == sorted(values)
    assert plan == init.preflight(image.raw_source(disk.path, n))
    assert plan["status"] == "ready" and plan["zero_verified"] is True
    assert (plan["sector"], plan["size"]) == (n, size)
    assert (plan["usable_start"], plan["usable_end"]) == (2*n + 16384, size - n - 16384)
    assert plan["write_bytes"] == 3*n
    assert plan["writes"] == [
        dict(region="backup_header", offset=size-n, length=n),
        dict(region="primary_header", offset=n, length=n),
        dict(region="mbr", offset=0, length=n),
    ]
    backup = Path(plan["backup_path"])
    assert backup.parent == tmp_path and backup.suffix == ".bak"
    assert disk.path.read_bytes() == bytes(size) and list(tmp_path.iterdir()) == [disk.path]
    calls = []
    result = init.execute(
        image.raw_source(disk.path, n), plan["confirmation"],
        progress=lambda done, total: calls.append((done, total)),
        committing=lambda: calls.append("commit"),
    )
    assert calls == values + ["commit"]
    assert result["status"] == "saved" and result["verified"] and "confirmation" not in result
    assert result["backup_path"] == plan["backup_path"]
    assert result["writes"] == plan["writes"]
    assert backup.read_bytes() == bytes(3*n + 32768)
    assert result["backup_sha256"] == sha256(backup.read_bytes()).hexdigest()
    assert set(tmp_path.iterdir()) == {disk.path, backup}

    raw = disk.path.read_bytes()
    assert len(raw) == size and raw[2*n:-n] == bytes(size - 3*n)
    assert raw[:446] == bytes(446) and raw[462:510] == bytes(48)
    assert raw[510:512] == b"\x55\xaa" and raw[512:n] == bytes(n-512)
    assert struct.unpack_from("<B3xII", raw, 450) == (0xEE, 1, size//n - 1)
    guid = UUID(plan["disk_guid"])
    assert guid.int
    for lba, array in [(1, 2), (size//n - 1, size//n - 1 - 16384//n)]:
        h = bytearray(raw[n*lba:n*(lba+1)])
        assert h[:8] == b"EFI PART" and h[56:72] == guid.bytes_le
        assert struct.unpack_from("<QQQQ", h, 24) == (
            lba, size//n - lba, 2 + 16384//n, size//n - 2 - 16384//n,
        )
        assert struct.unpack_from("<QIII", h, 72) == (array, 128, 128, zlib.crc32(bytes(16384)))
        crc = struct.unpack_from("<I", h, 16)[0]
        h[16:20] = bytes(4)
        assert crc == zlib.crc32(h[:92]) and h[92:] == bytes(n-92)

    fresh = image.inspect(disk.path)
    assert not fresh.parts and fresh.sector == n and fresh.gpt_health["mirror_agreement"]
    with pytest.raises(ValueError):
        init.preflight(fresh)
    with pytest.raises(ValueError):
        init.execute(fresh, plan["confirmation"])
    assert disk.path.read_bytes() == raw
    if not minimum:
        ops = [dict(action="create", start=1 << 20, length=2 << 20, alignment="mib")]
        edit = gpt_edit.begin(fresh, local=True).plan(ops)
        gpt_edit.save(fresh, ops, edit.confirmation(fresh))
        check_tsk(disk.path, n, [(1, 2)])


def test_saturated_mbr_count_without_large_file():
    disk = SimpleNamespace(size=(2**32 + 40)*512, sector=512)
    layout = init._empty_gpt(disk, bytes(32))
    assert struct.unpack_from("<II", layout.mbr, 454) == (1, 0xFFFFFFFF)
    assert struct.unpack_from("<Q", layout.primary, 32)[0] == disk.size//512 - 1


@pytest.mark.parametrize("fault", ["size", "short", "unaligned", "device", "candidate", "container", "text"])
def test_invalid_sources(tmp_path, fault):
    name = {"container": "blank.vhdx", "text": "blank.txt"}.get(fault, "zero.img")
    size = {"short": 4*512 + 32768 - 512, "unaligned": 65537}.get(fault, 65536)
    disk = blank(tmp_path, 1024 if fault == "size" else 512, size, name)
    if fault == "device":
        disk.number = 9
    if fault == "candidate":
        disk = image.CandidateDisk(disk.name, size, "RAW", 512, path=disk.path, identity=disk.identity)
    for fn, args in ((init.diagnose, ()), (init.preflight, ()), (init.execute, ("bad",))):
        with pytest.raises(ValueError):
            fn(disk, *args)
    assert disk.path.read_bytes() == bytes(size) and list(tmp_path.iterdir()) == [disk.path]


@WINDOWS
@pytest.mark.parametrize("suffix", [".IMG", ".dd", ".raw", ".bin"])
def test_hidden_nonzero_and_execute_rescan(tmp_path, monkeypatch, suffix):
    disk = blank(tmp_path, filename="zero" + suffix)
    # Even when metadata looks identical the second scan must see payload changes.
    monkeypatch.setattr(init.deep, "_stamp", lambda *_: bytes(32))
    plan = init.preflight(disk)
    with disk.path.open("r+b") as stream:
        stream.seek(init.CHUNK)
        stream.write(b"X")
    os.utime(disk.path, ns=(disk.path.stat().st_atime_ns, disk.identity[-1]))
    before = disk.path.read_bytes()
    with pytest.raises(ValueError, match="非零"):
        init.preflight(disk)
    with pytest.raises(ValueError, match="非零"):
        init.execute(disk, plan["confirmation"])
    assert disk.path.read_bytes() == before and list(tmp_path.iterdir()) == [disk.path]


@WINDOWS
@pytest.mark.parametrize("fault", ["token", "sector", "replace", "change", "alias", "busy", "exists"])
def test_stale_or_unsafe(tmp_path, fault):
    disk = blank(tmp_path)
    plan = init.preflight(disk)
    token = plan["confirmation"]
    backup = Path(plan["backup_path"])
    if fault == "token":
        token = "wrong"
    if fault == "sector":
        disk = image.raw_source(disk.path, 4096)
    if fault in ("replace", "change"):
        if fault == "replace":
            disk.path.rename(tmp_path / "prior")
        disk.path.write_bytes(bytes(disk.size))
        os.utime(disk.path, ns=(disk.path.stat().st_atime_ns, disk.identity[-1]))
        disk = image.raw_source(disk.path)
    if fault == "alias":
        (tmp_path / "alias.img").hardlink_to(disk.path)
    if fault == "exists":
        backup.write_bytes(b"keep")
    prior = set(tmp_path.iterdir())
    if fault == "busy":
        with disk.path.open("rb"), pytest.raises(OSError):
            init.execute(disk, token)
    else:
        with pytest.raises(ValueError):
            init.execute(disk, token)
    assert disk.path.read_bytes() == bytes(disk.size)
    assert set(tmp_path.iterdir()) == prior
    if fault == "exists":
        assert backup.read_bytes() == b"keep"


@WINDOWS
@pytest.mark.parametrize("when", ["preview", "verify", "commit"])
def test_cancel_before_commit(tmp_path, when):
    disk = blank(tmp_path)
    token = init.preflight(disk)["confirmation"]
    stop = Event()
    with pytest.raises(CancelledError):
        if when == "preview":
            init.preflight(disk, cancel=stop, progress=lambda *_: stop.set())
        else:
            init.execute(
                disk, token, cancel=stop, committing=stop.set if when == "commit" else None,
                progress=lambda *_: stop.set() if when == "verify" else None,
            )
    assert disk.path.read_bytes() == bytes(disk.size) and list(tmp_path.iterdir()) == [disk.path]


@WINDOWS
@pytest.mark.parametrize("fault", ["backup", "race", 1, 2, 3, "final", "rollback"])
def test_failed_writes(tmp_path, monkeypatch, fault):
    disk = blank(tmp_path)
    plan = init.preflight(disk)
    backup = Path(plan["backup_path"])
    write = init.repair._write
    calls = []

    def inject(stream, offset, data):
        calls.append(offset)
        if len(calls) == fault or (fault == "rollback" and len(calls) in (3, 4)):
            stream.seek(offset)
            stream.write(data[:-1])
            raise OSError("short write")
        write(stream, offset, data)

    monkeypatch.setattr(init.repair, "_write", inject)
    if fault == "backup":
        def fail(*args):
            raise OSError("backup verify")
        monkeypatch.setattr(init.target.Staged, "verify", fail)
    if fault == "race":
        publish = init.target.Staged.publish

        def late(staged, path):
            path.write_bytes(b"keep")
            publish(staged, path)

        monkeypatch.setattr(init.target.Staged, "publish", late)
    if fault == "final":
        monkeypatch.setattr(init.repair, "_plan", lambda *_: SimpleNamespace(status="blocked"))
    with pytest.raises(OSError) as error:
        init.execute(disk, plan["confirmation"])
    if fault in ("backup", "race"):
        assert not calls and not list(tmp_path.glob(".od-*.tmp"))
        assert backup.read_bytes() == b"keep" if fault == "race" else not backup.exists()
    else:
        assert calls and calls == calls[::-1]
        assert backup.read_bytes() == bytes(plan["backup_bytes"])
        assert ("无法确认已回滚" if fault == "rollback" else "已回滚并逐字节核对") in str(error.value)
    if fault != "rollback":
        assert disk.path.read_bytes() == bytes(disk.size)
