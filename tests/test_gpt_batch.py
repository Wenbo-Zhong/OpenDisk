"""Projected FAT32 targets, complete undo bytes and independent volume parsing."""
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from zipfile import ZipFile

from pyfatfs.PyFat import PyFat
import pytest
import pytsk3

from opendisk import fat, gpt_batch_undo as undo, gpt_edit as edit, gpt_init, image, partition_map, tsk
from test_gpt_edit import create, check_tsk
from test_gpt_repair import WINDOWS


@WINDOWS
@pytest.mark.parametrize("n", [512, 4096])
def test_batch_smoke(tmp_path, n):
    exe = os.getenv("OPENDISK_GUI_EXE")
    start = Path(__file__).resolve().parents[1] / "start_gui.py"
    command = [str(Path(exe).resolve())] if exe else [sys.executable, str(start)]
    run = subprocess.run(
        [*command, "--smoke-test-gpt-batch", str(n)], cwd=tmp_path,
        capture_output=True, timeout=120,
    )
    assert run.returncode == 0, run.stderr
    assert not list(tmp_path.iterdir())


def fmt(index, label="data"):
    return dict(action="format", create_index=index, label=label)


def identify(part, action):
    return dict(action=action, slot=part["slot"], partition_guid=part["partition_guid"])


def blank(n=512, mb=128):
    return edit.Session(
        gpt_init._empty_gpt(SimpleNamespace(sector=n, size=mb*edit.MIB), b"batch"), b"unit",
    )


def test_projection_identity_and_limits():
    base = blank()
    a = create(1, 40)
    b = create(44, 40, "第二个")
    ops = [a, fmt(1), b, fmt(3, "more")]
    plan = base.plan(ops)
    assert len(plan.formats) == 2 and plan.queue[3]["label"] == "MORE"
    report = plan.report(1, 1)
    assert report["regions"][0]["planned_filesystem"] == "FAT32"
    assert report["regions"][0]["planned_label"] == "DATA"
    assert report["next_skip"] == 2 and report["format_count"] == 2
    assert report["undo_supported"] and report["digest_scope"] == "gpt_metadata"
    assert plan.queue[:2] == base.plan(ops[:2]).queue
    first = plan.queue[0]
    by_slot = identify(first, "format")
    remove = identify(first, "delete")
    assert base.plan([a, by_slot]).formats[0].guid == first["partition_guid"]
    for invalid in (
        [fmt(1)], [a, fmt(0)], [a, fmt(-1)], [a, fmt(2)], [a, fmt(True)], [a, fmt(1.)],
        [a, fmt("1")], [a, fmt(1) | by_slot], [a, fmt(1) | {"start": 1}],
        [a, fmt(1, None)], [a, fmt(1, "A/B")], [a, fmt(1, "X"*12)],
        [a, by_slot | dict(slot=True)], [a, by_slot | dict(partition_guid="bad")],
        [a, fmt(1), fmt(1)], [a, by_slot, fmt(1)], [a, fmt(1), remove],
        [a, remove, b, fmt(1)], [a, remove, b, fmt(2)], [a, remove, b, by_slot],
        [create(1, 1), fmt(1)], [a | dict(kind="msr"), fmt(1)],
        [a | dict(kind="recovery"), fmt(1)], [a, fmt(1), b, fmt(2)],
    ):
        with pytest.raises(ValueError, match="第 .*项"):
            base.plan(invalid)
    assert base.plan(ops) == plan
    assert not base.plan([a, remove]).changed
    full = [op for i in range(16) for op in (create(1 + 41*i, 40), fmt(2*i+1))]
    large = blank(mb=700)
    assert len(large.plan(full).formats) == 16
    with pytest.raises(ValueError, match="32"):
        large.plan(full + [create(660, 1)])


def test_unchanged_gpt_with_format_and_confirmation_scope():
    base = blank()
    target = base.plan([create(1, 40)])
    current = edit.Session(target.layout, base.stamp)
    fmt1 = identify(target.queue[0], "format")
    plan = current.plan([fmt1])
    assert plan.changed and plan.layout == current.original
    disk = SimpleNamespace(path=Path("batch.img"))
    assert plan.confirmation(disk) != current.plan([fmt1 | dict(label="DATA")]).confirmation(disk)
    assert plan.backup_path(disk).suffix == ".odbak"
    assert target.backup_path(disk).suffix == ".odgpt"
    assert len(plan.report()["writes"]) == 5
    assert not current.plan([]).changed


def digest_with_originals(path, spans):
    """Reconstruct a digest from the actual untouched bytes and archive members."""
    result = sha256()
    with path.open("rb") as f:
        def copy(end):
            while f.tell() < end:
                block = f.read(min(edit.MIB, end-f.tell()))
                assert block
                result.update(block)

        for start, data in sorted(spans):
            assert start >= f.tell()
            copy(start)
            result.update(data)
            f.seek(len(data), 1)
        copy(path.stat().st_size)
    return result.hexdigest()


def verify_filesystem(path, volume):
    pf = PyFat(offset=volume.start)
    pf.open(path, read_only=True)
    try:
        assert pf.fat_type == PyFat.FAT_TYPE_FAT32 and pf.bytes_per_cluster == volume.cluster
        assert not any(pf.root_dir.get_entries()[:2])
    finally:
        pf.close()
    with path.open("rb") as f:
        reader = fat.Reader(f, volume.start, volume.length, None)
        assert reader.filesystem == "FAT32" and not list(reader.records())
        img = tsk.VolumeImage(reader)
        fs = pytsk3.FS_Info(img, type=pytsk3.TSK_FS_TYPE_FAT32)
        assert fs.open_dir(path="/") is not None
        assert fs.info.block_size == volume.sector
        assert fs.info.block_count == volume.length // volume.sector


@WINDOWS
@pytest.mark.parametrize("mode", ["failure", "undo", "new-file"])
def test_replace_populated_volume_rolls_back_4k(tmp_path, monkeypatch, mode):
    """Keep an existing fragmented file on rollback/undo. Never replace a later file."""
    import struct
    from opendisk import fat_format
    from test_fat_format import prepared, GUID, SLOT, MIB

    with TemporaryDirectory(dir=tmp_path) as folder:
        disk = prepared(Path(folder), n=4096, populated=False)
        first = fat_format.preflight(disk, SLOT, GUID)
        fat_format.execute(disk, SLOT, GUID, "", first["confirmation"])
        n = first["sector"]
        assert first["cluster_size"] == n == 4096
        root = MIB + first["write_bytes"] - n
        contents = b"A"*n + b"B"*n + b"END"
        # Allocate a fragmented chain 3 -> 5 -> 4 in both FATs.
        with disk.path.open("r+b") as f:
            for sector in (1, 7):
                f.seek(MIB + sector*n + 488)
                f.write(struct.pack("<II", first["cluster_count"]-4, 6))
            for i in range(2):
                f.seek(MIB + 32*n + i*first["fat_bytes"] + 12)
                f.write(struct.pack("<III", 5, 0x0FFFFFFF, 4))
            f.seek(root)
            f.write(struct.pack("<11sB14xHI", b"OLD     BIN", 32, 3, len(contents)))
            for i, cluster in enumerate((3, 5, 4)):
                f.seek(root + (cluster-2)*n)
                f.write(contents[i*n:(i+1)*n])

        def read_file():
            with disk.path.open("rb") as f:
                reader = fat.Reader(f, MIB, 272*MIB, None)
                assert [r[0] for r in reader.records()] == ["/OLD.BIN"]
                img = tsk.VolumeImage(reader)
                fs = pytsk3.FS_Info(img, type=pytsk3.TSK_FS_TYPE_FAT32)
                return fs.open(path="/OLD.BIN").read_random(0, len(contents))

        assert read_file() == contents
        before = digest_with_originals(disk.path, [])
        disk = image.inspect(disk.path)
        assert disk.sector == 4096
        ops = [
            dict(action="delete", slot=SLOT, partition_guid=GUID),
            create(1, 272, "replacement"), fmt(2),
        ]
        plan = edit.begin(disk, local=True).plan(ops)
        check = fat_format._verify
        verified = []

        def fail_after_check(stream, source, layout, volume, expected):
            check(stream, source, layout, volume, expected)
            verified.append(volume.guid)
            raise OSError("late failure")

        if mode == "failure":
            monkeypatch.setattr(fat_format, "_verify", fail_after_check)
            with pytest.raises(OSError, match="已回滚.*late failure"):
                edit.save(disk, ops, plan.confirmation(disk))
            assert verified == [plan.queue[1]["partition_guid"]]
        else:
            saved = edit.save(disk, ops, plan.confirmation(disk))
            disk = image.inspect(disk.path)
            args = saved["backup_path"], saved["undo_proof"]
            ready = undo.preflight(disk, *args)
            assert ready["proof_verified"] and ready["payload_verified"]
            if mode == "new-file":
                # Write a real, allocated file into the freshly formatted
                # partition. Keep the root label and change both FAT copies.
                stamp = disk.path.stat()
                with disk.path.open("r+b") as f:
                    for sector in (1, 7):
                        f.seek(MIB + sector*n + 488)
                        f.write(struct.pack("<II", first["cluster_count"]-2, 4))
                    for i in range(2):
                        f.seek(MIB + 32*n + i*first["fat_bytes"] + 12)
                        f.write(struct.pack("<I", 0x0FFFFFFF))
                    f.seek(root + 32)
                    f.write(struct.pack("<11sB14xHI", b"NEW     TXT", 32, 3, 5))
                    f.seek(root + n)
                    f.write(b"later")
                os.utime(disk.path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
                disk = image.inspect(disk.path)
                after = digest_with_originals(disk.path, [])
                review = undo.preflight(disk, args[0])
                assert review["archive_verified"] and review["payload_verified"] is False
                assert review["status"] == "preview" and "confirmation" not in review
                with pytest.raises(ValueError, match="新文件"):
                    undo.preflight(disk, *args)
                with pytest.raises(ValueError, match="新文件"):
                    undo.execute(disk, *args, ready["confirmation"])
                assert not Path(ready["backup_path"]).exists()
                assert digest_with_originals(disk.path, []) == after
                with disk.path.open("rb") as f:
                    reader = fat.Reader(f, MIB, 272*MIB, None)
                    assert [r[0] for r in reader.records()] == ["/NEW.TXT"]
                    img = tsk.VolumeImage(reader)
                    fs = pytsk3.FS_Info(img, type=pytsk3.TSK_FS_TYPE_FAT32)
                    assert fs.open(path="/NEW.TXT").read_random(0, 5) == b"later"
                return
            assert undo.execute(disk, *args, ready["confirmation"])["verified"]
        assert plan.backup_path(disk).is_file()
        assert digest_with_originals(disk.path, []) == before
        assert read_file() == contents


@WINDOWS
@pytest.mark.parametrize("n, mb", [(512, 40), (4096, 272)])
def test_whole_image_from_backup(tmp_path, n, mb):
    with TemporaryDirectory(dir=tmp_path) as folder:
        root = Path(folder)
        path = root / "练习.img"
        base = blank(n, mb*2+8)
        initial = base.plan([create(1, mb, "旧分区"), create(mb*2+5, 1, "邻居")])
        old = initial.layout
        high = mb+3
        with path.open("xb") as f:
            f.write(old.mbr + old.primary)
            for i, start in enumerate([1, high]):
                f.seek(start * edit.MIB - n)
                f.write(bytes([30+i]) * (2*edit.MIB + n))
                f.seek((start+mb)*edit.MIB - n)
                f.write(b"X"*n)
            f.seek((mb*2+5)*edit.MIB)
            f.write(b"Z"*edit.MIB)
            f.seek(old.size-len(old.backup))
            f.write(old.backup)
        original = digest_with_originals(path, [])
        disk = image.inspect(path)
        session = edit.begin(disk, local=True)
        ops = [
            identify(initial.queue[0], "delete"),
            create(high, mb, "ESP") | dict(kind="esp"), fmt(2, "efi"),
            create(1, mb, "新数据"), fmt(4, "test"),
        ]
        plan = session.plan(ops)
        assert len(plan.report()["writes"]) == 14
        assert [v.slot for v in plan.formats] == [1, 3]
        assert set(root.iterdir()) == {path}
        token = plan.confirmation(disk)
        for other in (ops[:-1], ops[:-1]+[fmt(4, "X")]):
            with pytest.raises(ValueError, match="确认码"):
                edit.save(disk, other, token)
        assert digest_with_originals(path, []) == original and len(list(root.iterdir())) == 1
        events = []
        result = edit.save(disk, ops, token, progress=lambda a,b: events.append((a,b)),
                           committing=lambda: events.append("commit"))
        assert result["verified"] and result["formatted"] == 2 and result["status"] == "saved"
        assert events[-1] == "commit" and events[-2][0] == events[-2][1]
        assert events[:-1] == sorted(events[:-1])
        assert len(result["undo_proof"]) == 64 and "confirmation" not in result
        backup = Path(result["backup_path"])
        assert set(root.iterdir()) == {path, backup}
        assert backup.stat().st_size == result["backup_bytes"]
        assert sha256(backup.read_bytes()).hexdigest() == result["backup_sha256"]
        restored = []
        with ZipFile(backup) as archive, path.open("rb") as f:
            assert archive.testzip() is None
            manifest = json.loads(archive.read("manifest.json"))
            assert manifest["operations"] == result["operations"]
            raw = archive.read("gpt.bin")
            assert raw == old.raw and sha256(raw).hexdigest() == manifest["gpt_sha256"]
            cursor = 0
            for r in manifest["gpt_regions"]:
                restored.append((r["offset"], raw[cursor:cursor+r["length"]]))
                cursor += r["length"]
            assert cursor == len(raw)
            assert image.read_at(f, 0, n) == old.mbr
            assert image.read_at(f, n, len(old.primary)) == plan.layout.primary
            assert image.read_at(f, disk.size-len(old.backup), len(old.backup)) == plan.layout.backup
            assert len(manifest["prefixes"]) == 2
            for r, v in zip(manifest["prefixes"], plan.formats):
                data = archive.read(r["member"])
                assert r["offset"] == v.start and r["length"] == v.prefix == len(data)
                assert sha256(data).hexdigest() == r["sha256"]
                assert sha256(image.read_at(f, v.start, v.prefix)).hexdigest() == r["expected_sha256"]
                restored.append((r["offset"], data))
                verify_filesystem(path, v)
        assert digest_with_originals(path, restored) == original
        check_tsk(path, n, [(1, mb), (high, mb), (mb*2+5, 1)])
        assert [partition_map.filesystem(p) for p in partition_map.open_for_display(path).parts] == [
            "FAT32?", "FAT32?", "",
        ]
        disk = image.inspect(path)
        args = backup, result["undo_proof"]
        review = undo.preflight(disk, *args)
        assert review["status"] == "ready" and review["format_count"] == 2
        assert review["total_changes"] == 2 and len(review["writes"]) == 14
        done = undo.execute(disk, *args, review["confirmation"])
        assert done["verified"] and done["status"] == "saved"
        assert digest_with_originals(path, []) == original
        assert sha256(backup.read_bytes()).hexdigest() == result["backup_sha256"]
        check_tsk(path, n, [(1, mb), (mb*2+5, 1)])
        with pytest.raises(ValueError):
            undo.preflight(image.inspect(path), *args)
