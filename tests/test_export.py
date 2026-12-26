"""Ordinary synthetic images only, destinations private to each test."""

from contextlib import closing
from hashlib import sha256
import os
import stat
import struct
from threading import Event
from types import SimpleNamespace

import pytest
from opendisk import catalog, export, export_target, image, index_file
from test_ntfs import sample, file, resident
from test_ads import sample as ads
from test_deleted_preview import deleted_ntfs
from test_fat import sample as fat
from test_fat_backend import formatted
from test_picture_interfaces import gallery, OFFSET
from test_search import tree

FIRST = 38 * 512
SECOND = 51 * 512
BOTH = [FIRST, SECOND]


def setup_image(root, data=None):
    path = root / "image.raw"
    path.write_bytes(sample() if data is None else data)
    out = root / "目标"
    out.mkdir()
    return image.inspect(path), out


def plan_for(d, out, entries=BOTH, **kw):
    return export.preflight(d, entries, destination=out, **kw)


def run(plan, **kw):
    return export.execute(plan, plan.report["confirmation"], **kw)


def test_explicit(tmp_path):
    d, out = setup_image(tmp_path)
    other = out / "keep"
    other.write_bytes(b"unchanged")
    before = sha256(d.path.read_bytes()).digest()
    p = plan_for(d, out)
    assert p.report["counts"]["ready"] == 2 and p.report["ready_bytes"] == 9
    assert p.report["target_checked"] and p.report["confirmation"]
    for bad in [None, "", "wrong"]:
        assert export.execute(p, bad)["counts"]["not_processed"] == 2
    assert list(out.iterdir()) == [other]
    report = run(p)
    assert report["counts"]["success"] == 2 and not report["partial"]
    assert report["exported_bytes"] == 9 and not report["confirmation"]
    assert (out / "报告.txt").read_bytes() == b"test"
    assert (out / "active.bin").read_bytes() == b"12345"
    assert all(
        sha256((out / r["name"]).read_bytes()).hexdigest() == r["sha256"]
        for r in report["items"]
    )
    assert run(p)["counts"]["skipped"] == 2
    assert (
        sha256(d.path.read_bytes()).digest() == before
        and other.read_bytes() == b"unchanged"
    )


@pytest.mark.parametrize("entries", [[], [-1], [True], [0] * 101, ["123"], [2**63]])
def test_offsets(tmp_path, entries):
    d, out = setup_image(tmp_path)
    with pytest.raises(ValueError):
        plan_for(d, out, entries)
    assert not list(out.iterdir())


def test_bad_and_directory(tmp_path):
    d, out = setup_image(tmp_path)
    p = plan_for(d, out, [0, d.size, 36 * 512, SECOND])
    r = run(p)
    assert r["counts"]["skipped"] == 3 and r["counts"]["success"] == 1 and r["partial"]


@pytest.mark.parametrize(
    "name",
    [
        "..",
        ".",
        "../evil",
        "..\\evil",
        "a/b",
        "A:ads",
        "nul.txt",
        "COM1",
        "conout$",
        "a.",
        "a ",
        "bad?",
        "a\u202etxt",
        "a\ufffd",
        "CON .jpg",
        "lpt²",
    ],
)
def test_bad_leaf(tmp_path, name):
    raw = sample()
    raw[SECOND : SECOND + 1024] = file(18, name, extra=resident(128, b"payload"))
    d, out = setup_image(tmp_path, raw)
    p = plan_for(d, out, [SECOND])
    assert p.report["counts"]["skipped"] == 1 and not p.report["confirmation"]
    assert not list(out.iterdir()) and not (tmp_path / "evil").exists()


@pytest.mark.parametrize("kind", ["ntfs_reparse", "attr", "link_count", "standard"])
def test_link_record(tmp_path, kind):
    raw = sample()
    extra = resident(128, b"example")
    if kind == "attr":
        extra += resident(0xC0, b"bogus")
    if kind == "standard":
        info = bytearray(48)
        struct.pack_into("<I", info, 32, 0x400)
        extra += resident(16, info)
    r = file(18, "notfile.txt", extra=extra)
    if kind == "link_count":
        struct.pack_into("<H", r, 18, 2)
    if kind == "ntfs_reparse":
        struct.pack_into("<I", r, 56 + 24 + 56, 0x400)
    raw[SECOND : SECOND + 1024] = r
    d, out = setup_image(tmp_path, raw)
    assert not plan_for(d, out, [SECOND]).report["confirmation"]
    assert not list(out.iterdir())


@pytest.mark.parametrize(
    "kind", ["parent", "missing", "file", "same", "ads", "reserved", "root"]
)
def test_invalid_folder(tmp_path, kind):
    d, out = setup_image(tmp_path)
    dest = {
        "parent": out / ".." / out.name,
        "missing": out / "new",
        "file": d.path,
        "same": tmp_path,
        "ads": str(out) + ":x",
        "reserved": out / "NUL",
        "root": tmp_path.anchor,
    }[kind]
    p = plan_for(d, dest)
    assert not p.report["confirmation"] and p.report["target_error"]
    assert not list(out.iterdir()) and d.path.read_bytes() == sample()


def test_reparse_guard(tmp_path, monkeypatch):
    d, out = setup_image(tmp_path)
    p = plan_for(d, out)
    real = export_target._api

    def wrapped():
        api = real()
        get = api.GetFileAttributesW
        api.GetFileAttributesW = lambda s: get(s) | (
            stat.FILE_ATTRIBUTE_REPARSE_POINT if s == str(out) else 0
        )
        return api

    monkeypatch.setattr(export_target, "_api", wrapped)
    assert plan_for(d, out).report["target_error"]
    assert run(p)["counts"]["not_processed"] == 2 and not list(out.iterdir())


def test_batch_case_unicode_collision(tmp_path):
    d = tree(tmp_path / "collision.img")
    out = tmp_path / "out"
    out.mkdir()
    p = plan_for(d, out, [*BOTH, 53 * 512])
    assert [r["code"] for r in p.report["items"]] == ["collision"] * 3
    assert not p.report["confirmation"] and not list(out.iterdir())
    assert plan_for(d, out, [FIRST, FIRST]).report["counts"]["skipped"] == 2


@pytest.mark.parametrize("when", ["before", "after", "inside", "commit", "directory"])
def test_target_appears(tmp_path, when, monkeypatch):
    d, out = setup_image(tmp_path)
    other = out / "ACTIVE.bin"
    if when == "before":
        other.write_bytes(b"other")
    p = plan_for(d, out)
    if when == "directory":
        other.mkdir()
    if when == "after":
        other.write_bytes(b"other")
    if when == "inside":
        original = export_target.Staged.flush

        def appear(stage):
            original(stage)
            if (out / "报告.txt").exists():
                other.write_bytes(b"other")

        monkeypatch.setattr(export_target.Staged, "flush", appear)
    if when == "commit":
        # The last existence check already returned false. Invoke real OS rename.
        orig = export_target._rename

        def appear(k, h, path):
            if path.name == "active.bin":
                other.write_bytes(b"other")
            return orig(k, h, path)

        monkeypatch.setattr(export_target, "_rename", appear)
    r = run(p)
    assert r["partial"] and r["items"][1]["code"] == "exists"
    assert r["counts"]["success"] == 1 and (out / "报告.txt").read_bytes() == b"test"
    assert other.is_dir() if when == "directory" else other.read_bytes() == b"other"
    assert len(list(out.iterdir())) == 2


@pytest.mark.parametrize("kind", ["directory", "file"])
def test_target_swap(tmp_path, kind):
    d, out = setup_image(tmp_path)
    p = plan_for(d, out)
    saved = tmp_path / "saved"
    out.rename(saved)
    if kind == "directory":
        out.mkdir()
    else:
        out.write_bytes(b"swap")
    r = run(p)
    assert r["counts"]["not_processed"] == 2 and r["error"]
    assert not list(saved.iterdir())
    assert (
        not list(out.iterdir()) if kind == "directory" else out.read_bytes() == b"swap"
    )


@pytest.mark.parametrize("when", ["early", "preflight", "staging", "between", "after"])
def test_cancel(tmp_path, when, monkeypatch):
    d, out = setup_image(tmp_path)
    stop = Event()
    if when == "early":
        stop.set()

    def progress(i, n):
        if i == 1:
            stop.set()

    p = plan_for(
        d, out, cancel=stop, progress=progress if when == "preflight" else None
    )
    if when in ("early", "preflight"):
        assert p.report["cancelled"] and not p.report["confirmation"]
        assert p.report["counts"]["not_processed"] == 2 and not list(out.iterdir())
        return
    if when == "staging":
        original = export_target.Staged.write

        def cancel(stage, data):
            original(stage, data)
            stop.set()

        monkeypatch.setattr(export_target.Staged, "write", cancel)
    if when == "after":
        original = export_target._rename

        def cancel(k, h, path):
            original(k, h, path)
            stop.set()

        monkeypatch.setattr(export_target, "_rename", cancel)
    r = run(p, cancel=stop, progress=progress if when == "between" else None)
    n = int(when != "staging")
    assert r["cancelled"] and r["counts"]["success"] == n
    assert r["counts"]["not_processed"] == 2 - n and r["partial"] == bool(n)
    assert len(list(out.iterdir())) == n and d.path.read_bytes() == sample()


@pytest.mark.parametrize("kind", ["flush", "write", "commit"])
def test_io_error(tmp_path, kind, monkeypatch):
    d, out = setup_image(tmp_path)
    p = plan_for(d, out)

    def fail(*args):
        raise OSError("disk full")

    monkeypatch.setattr(
        export_target.Staged, {"commit": "publish"}.get(kind, kind), fail
    )
    result = run(p)
    assert result["counts"]["failed"] == 2 and result["exported_bytes"] == 0
    assert not list(out.iterdir())


def test_space(tmp_path, monkeypatch):
    d, out = setup_image(tmp_path)
    monkeypatch.setattr(export.shutil, "disk_usage", lambda _: SimpleNamespace(free=5))
    p = plan_for(d, out)
    assert p.report["items"][1]["code"] == "no_space"
    monkeypatch.setattr(export.shutil, "disk_usage", lambda _: SimpleNamespace(free=0))
    assert run(p)["items"][0]["code"] == "no_space"
    assert not list(out.iterdir())


@pytest.mark.parametrize("kind", ["replace", "changed", "preserve_mtime", "name"])
def test_changed_source(tmp_path, kind):
    d, out = setup_image(tmp_path)
    p = plan_for(d, out, [SECOND])
    stamp = d.path.stat()
    if kind == "replace":
        d.path.rename(tmp_path / "old.raw")
        d.path.write_bytes(sample())
    else:
        raw = sample()
        if kind == "name":
            raw[SECOND : SECOND + 1024] = file(
                18, "other.txt", extra=resident(128, b"12345")
            )
        else:
            pos = raw.index(b"12345")
            raw[pos] ^= 1
        d.path.write_bytes(raw)
    if kind != "changed":
        os.utime(d.path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    r = run(p)
    assert r["items"][0]["status"] in ("not_processed", "failed")
    assert not list(out.iterdir())


def test_tamper(tmp_path):
    d, out = setup_image(tmp_path)
    p = plan_for(d, out)
    p.report["items"][0]["name"] = "../evil"
    assert run(p)["counts"]["not_processed"] == 2
    assert not list(out.iterdir()) and not (tmp_path / "evil").exists()


def test_default_only_and_empty(tmp_path):
    raw = ads()
    d, out = setup_image(tmp_path, raw)
    assert run(plan_for(d, out, [SECOND]))["counts"]["success"] == 1
    assert (out / "sample.bin").read_bytes() == b"public" and len(
        list(out.iterdir())
    ) == 1
    raw[SECOND : SECOND + 1024] = file(18, "empty.txt", extra=resident(128, b""))
    d.path.write_bytes(raw)
    assert run(plan_for(image.inspect(d.path), out, [SECOND]))["counts"]["success"] == 1
    assert (out / "empty.txt").read_bytes() == b""


@pytest.mark.parametrize(
    "state", ["free", "conflict", "unknown", "incomplete", "changed"]
)
def test_deleted_ntfs(tmp_path, state):
    raw, offset = deleted_ntfs(state)
    if state != "incomplete":
        pos = raw.index(struct.pack("<QQQ", 1024, 520, 515))
        struct.pack_into("<Q", raw, pos + 16, 520)
    d, out = setup_image(tmp_path, raw)
    p = plan_for(d, out, [offset])
    if state == "changed":
        stamp = d.path.stat()
        data, _ = deleted_ntfs("conflict")
        raw[16 * 512 : 18 * 512] = data[16 * 512 : 18 * 512]
        d.path.write_bytes(raw)
        os.utime(d.path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        assert run(p)["counts"]["failed"] == 1 and not list(out.iterdir())
    elif state == "free":
        assert run(p)["counts"]["success"] == 1
        assert (out / "test.bin").read_bytes() == b"a" * 512 + b"b" * 8
    else:
        assert not p.report["confirmation"]
        assert p.report["items"][0]["code"] == (
            "incomplete" if state == "incomplete" else "allocation_blocked"
        )


@pytest.mark.parametrize("typ", [16, 32])
def test_tsk_export(tmp_path, typ):
    d, n = formatted(tmp_path / "fat.img", typ)
    out = tmp_path / "out"
    out.mkdir()
    (row,) = catalog.catalog(d)["files"]
    assert run(plan_for(d, out, [row["entry_offset"]]))["counts"]["success"] == 1
    assert next(out.iterdir()).read_bytes() == b"A" * n + b"BBBB"


@pytest.mark.parametrize("length", [512, 513])
def test_fat_deleted_limit(tmp_path, length):
    path = tmp_path / "fat.img"
    root = fat(path, partition=True)
    with path.open("r+b") as f:
        f.seek(root + 32 + 28)
        f.write(struct.pack("<I", length))
    d = image.inspect(path)
    out = tmp_path / "out"
    out.mkdir()
    p = plan_for(d, out, [root + 32], part=1)
    if length == 512:
        assert (
            run(p)["counts"]["success"] == 1
            and next(out.iterdir()).stat().st_size == 512
        )
    else:
        assert p.report["items"][0]["code"] == "incomplete" and not list(out.iterdir())


def test_exfat_index(tmp_path):
    d = gallery(tmp_path / "gallery.img")
    idx = tmp_path / "test.odix"
    with closing(catalog.scan(d)) as scan:
        index_file.save(scan, d, None, idx)
    before = [p.read_bytes() for p in (d.path, idx)]
    out = tmp_path / "out"
    out.mkdir()
    with closing(index_file.load(d, None, idx)) as scan:
        p = plan_for(d, out, [OFFSET + 4 * 96], scan=scan)
        assert run(p)["counts"]["success"] == 1
        assert (out / "fake.png").read_bytes() == b"only text"
    assert before == [p.read_bytes() for p in (d.path, idx)]


def test_budget(tmp_path, monkeypatch):
    d, out = setup_image(tmp_path)
    monkeypatch.setattr(export, "MAX_BYTES", 8)
    p = plan_for(d, out)
    assert p.report["items"][1]["code"] == "budget" and p.report["ready_bytes"] == 4
    assert run(p)["partial"]


def test_staged_handle_identity(tmp_path, monkeypatch):
    d, out = setup_image(tmp_path)
    p = plan_for(d, out, [SECOND])
    original = export_target.Staged.flush

    def attempt(stage):
        original(stage)
        (temp,) = out.iterdir()
        # A competing writer must not be able to substitute ordinary bytes
        # at the staging name or rewrite the source while this batch is active.
        with pytest.raises(PermissionError):
            temp.rename(out / "rogue")
        with pytest.raises(PermissionError):
            with temp.open("r+b"):
                pass
        with pytest.raises(PermissionError):
            with d.path.open("r+b"):
                pass

    monkeypatch.setattr(export_target.Staged, "flush", attempt)
    assert run(p)["counts"]["success"] == 1
    assert (out / "active.bin").read_bytes() == b"12345" and len(
        list(out.iterdir())
    ) == 1


def test_injected_temp_collision(tmp_path, monkeypatch):
    d, out = setup_image(tmp_path)
    token = "b" * 32
    occupied = out / (".od-" + token + ".tmp")
    occupied.write_bytes(b"keep")
    monkeypatch.setattr(export_target, "uuid4", lambda: SimpleNamespace(hex=token))
    r = run(plan_for(d, out, [SECOND]))
    assert r["counts"]["failed"] == 1 and occupied.read_bytes() == b"keep"
    assert list(out.iterdir()) == [occupied]


def test_io_failure_after_success(tmp_path, monkeypatch):
    d, out = setup_image(tmp_path)
    orig = export_target.Staged.write

    def fail_second(stage, data):
        if data == b"12345":
            raise OSError("quota")
        orig(stage, data)

    monkeypatch.setattr(export_target.Staged, "write", fail_second)
    r = run(plan_for(d, out))
    assert r["partial"] and r["exported_bytes"] == 4
    assert [v["status"] for v in r["items"]] == ["success", "failed"]
    assert list(out.iterdir()) == [out / "报告.txt"]


def test_metadata_conflict(tmp_path):
    raw, offset = deleted_ntfs("free")
    raw[raw.index(bytes([17, 1, 80, 17, 1, 10, 0])) + 2] = 4
    d, out = setup_image(tmp_path, raw)
    r = plan_for(d, out, [offset]).report
    assert r["items"][0]["code"] == "invalid_mapping" and not r["confirmation"]


def test_short_read_cleanup(tmp_path, monkeypatch):
    d, out = setup_image(tmp_path)
    p = plan_for(d, out)
    monkeypatch.setattr(export.image, "read_at", lambda *_: b"")
    r = run(p)
    assert r["counts"]["failed"] == 2 and not list(out.iterdir())
