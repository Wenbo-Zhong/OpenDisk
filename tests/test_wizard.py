"""Ordinary synthetic images only. No device inventory or target writes."""

from concurrent.futures import CancelledError
from contextlib import closing
from threading import Event
from dataclasses import replace

import pytest

from opendisk import catalog, image, index_file, search, wizard
from opendisk.wizard import guide, Request
from opendisk.discovery import find_volumes
from opendisk.preview import preview
from opendisk.export import preflight
from test_deleted_preview import deleted_exfat, deleted_ntfs
from test_discovery import BASE, digest, lost, fixture
from test_export import FIRST, SECOND
from test_fat import sample as fat
from test_ntfs import sample
from test_scan_index import many, fixture as filesystem
from test_search import tree


@pytest.mark.parametrize("scenario", ["deleted", "damaged", "lost"])
def test_same_as_professional(tmp_path, scenario):
    path = tmp_path / "镜像.img"
    d = (
        lost(path)
        if scenario == "lost"
        else fixture(path, sample(scenario == "damaged"))
    )
    before = digest(path)
    offset = FIRST
    if scenario == "lost":
        batch = find_volumes(d, BASE, d.size)
        assert wizard.candidates(batch.report)["browsable"] == 2
        d = batch.volume(BASE)
        offset += BASE
    with closing(catalog.scan(d)) as scan:
        req = Request(
            scenario, preview_offset=offset, file_offset=1, length=2, entries=(offset,)
        )
        result = guide(d, req, scan=scan)
        assert result["stage"] == "checklist"
        expected = scan.page(
            d,
            deleted=scenario == "deleted",
            options=search.FileQuery(
                kind="file", group="unlinked" if scenario == "damaged" else "all"
            ),
            limit=25,
        )
        assert result["listing"] == expected
        assert result["preview"] == dict(
            status="read", **preview(d, offset, file_offset=1, length=2)
        )
        assert (
            result["preview"]["text"] == "es" and result["preview"]["next_offset"] == 3
        )
        assert "next_preview" in result["next_actions"]
        report = result["checklist"]
        assert report == preflight(d, [offset], scan=scan).report
        assert not report["target_checked"] and report["confirmation"] is None
        assert result["candidate"] == (scenario == "lost")
        assert report["ready_bytes"] == 4 and not report["exported_bytes"]
    assert digest(path) == before and list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize("fs", ["NTFS", "exFAT", "FAT16", "FAT32"])
@pytest.mark.parametrize("partition", [True, False])
def test_reuse_saved_index(tmp_path, monkeypatch, fs, partition):
    d = filesystem(tmp_path / "index.img", fs, partition)
    part = 1 if partition else None
    index = tmp_path / "test.odix"
    if partition:
        with pytest.raises(ValueError, match="请选择"):
            guide(d, Request("deleted"))
    with closing(catalog.scan(d, part)) as scan:
        expected = guide(d, Request("damaged"), part, scan=scan)
        index_file.save(scan, d, part, index)
    hashes = digest(index), digest(d.path)
    monkeypatch.setattr(catalog, "scan", lambda *a, **k: pytest.fail("rescanned"))
    with closing(index_file.load(d, part, index)) as scan:
        assert guide(d, Request("damaged"), part, scan=scan) == expected
        assert expected["filters"]["group"] == "all"
        assert "可解析" in expected["advice"]
        listing = guide(d, Request("deleted"), part, scan=scan)["listing"]
        assert all(f["deleted"] and not f["directory"] for f in listing["files"])
    assert hashes == (digest(index), digest(d.path))


def test_damage_no_silent_widening(tmp_path):
    d = fixture(tmp_path / "stale.img", sample(True))
    req = Request("damaged", contains="active")
    r = guide(d, req)
    assert "show_all" in r["next_actions"] and r["listing"]["matched"] == 0
    assert "未找到" in r["advice"]
    assert guide(d, replace(req, all_files=True))["listing"]["matched"] == 1
    with pytest.raises(ValueError, match="范围"):
        guide(d, replace(req, entries=(SECOND,)))
    # Unlinked is independent from deleted. Keep a live orphan even if no tombstones exist.
    raw = sample(True)
    raw[FIRST + 22] = 1
    d = fixture(tmp_path / "active.img", raw)
    r = guide(d, Request("damaged", preview_offset=FIRST))
    assert r["preview"]["text"] == "test" and not r["preview"]["deleted"]
    assert not guide(d, Request("deleted"))["listing"]["matched"]


def test_invalid_parent_and_unreadable_volume(tmp_path):
    raw = sample()
    raw[36 * 512 + 510] ^= 1
    d = fixture(tmp_path / "torn.img", raw)
    r = guide(d, Request("damaged"))
    assert r["listing"]["invalid"] and r["listing"]["files"][0]["unlinked"]
    with pytest.raises(ValueError, match="目录无法读取"):
        guide(fixture(tmp_path / "blank.img", bytes(2048)), Request("damaged"))


def test_multiple_pages_reuse(tmp_path, monkeypatch):
    d = tree(tmp_path / "同名.img")
    with closing(catalog.scan(d)) as scan:
        monkeypatch.setattr(catalog, "scan", lambda *a, **k: pytest.fail("rescanned"))
        req = Request("damaged", contains="ÉTÉ_%", limit=1)
        seen = []
        for n in range(3):
            listing = guide(d, replace(req, skip=n), scan=scan)["listing"]
            assert listing["matched"] == 3
            seen.append(listing["files"][0]["entry_offset"])
        assert len(set(seen)) == 3
        report = guide(d, replace(req, skip=2, entries=tuple(seen)), scan=scan)[
            "checklist"
        ]
        assert [r["entry_offset"] for r in report["items"]] == seen
        assert not report["target_checked"]
        with pytest.raises(ValueError, match="范围"):
            guide(d, replace(req, contains="no-match", entries=(seen[0],)), scan=scan)


def test_one_scan_and_retry_after_cancel(tmp_path, monkeypatch):
    p = tmp_path / "many.img"
    many(p)
    d = image.inspect(p)
    with closing(catalog.scan(d)) as scan:
        monkeypatch.setattr(catalog, "scan", lambda *a, **k: pytest.fail("rescanned"))
        records = []
        for skip in range(0, 600, 25):
            page = guide(d, Request("damaged", skip=skip), scan=scan)["listing"]
            records.extend(r["entry_offset"] for r in page["files"])
        assert len(set(records)) == len(records) == 600
        cancel = Event()
        cancel.set()
        with pytest.raises(CancelledError):
            guide(d, Request("deleted"), scan=scan, cancel=cancel)
        assert guide(d, Request("deleted"), scan=scan)["listing"]["matched"] == 200


@pytest.mark.parametrize("make", [deleted_ntfs, deleted_exfat])
@pytest.mark.parametrize("state", ["free", "unknown", "conflict"])
def test_cluster_state(tmp_path, make, state):
    raw, offset = make(state)
    d = fixture(tmp_path / "deleted.img", raw)
    r = guide(
        d,
        Request(
            "deleted",
            preview_offset=offset,
            file_offset=510,
            length=4,
            entries=(offset,),
        ),
    )
    if state == "free":
        assert r["preview"]["text"] == "aabb" and "空闲" in r["preview"]["note"]
    else:
        assert r["preview"]["status"] == "blocked" and "hex" not in r["preview"]
        assert r["checklist"]["counts"]["skipped"] == 1
        assert "review_destination_locally" not in r["next_actions"]


@pytest.mark.parametrize("fat32", [True, False])
def test_only_first_cluster(tmp_path, fat32):
    path = tmp_path / "fat.img"
    pos = fat(path, fat32) + 32
    disk = image.inspect(path)
    req = Request("deleted", preview_offset=pos, entries=(pos,), length=4096)
    r = guide(disk, req)
    assert r["preview"]["bytes_read"] == 512 and r["preview"]["next_offset"] is None
    assert r["checklist"]["items"][0]["code"] == "incomplete"
    assert guide(disk, replace(req, file_offset=512))["preview"]["status"] == "blocked"


@pytest.mark.parametrize(
    "args",
    [
        {"scenario": "unknown"},
        {"all_files": True},
        {"length": 4097},
        {"file_offset": 1},
        {"limit": 0},
        {"limit": 101},
        {"skip": -1},
        {"skip": 100001},
        {"contains": "x" * 257},
        {"preview_offset": FIRST, "file_offset": 67108865},
        {"entries": (True,)},
        {"entries": (FIRST, FIRST)},
        {"entries": tuple(range(101))},
        {"preview_offset": -1},
    ],
)
def test_invalid_request(args):
    with pytest.raises(ValueError):
        Request(**{"scenario": "deleted", **args})


@pytest.mark.parametrize("offset", [SECOND, 36 * 512, FIRST + 1, 2**62])
def test_no_out_of_scope_selection(tmp_path, offset):
    d = fixture(tmp_path / "unrelated.img", sample())
    for request in [
        Request("deleted", preview_offset=offset),
        Request("deleted", entries=(FIRST, offset)),
    ]:
        with pytest.raises(ValueError, match="当前场景"):
            guide(d, request)


def test_lost_scope(tmp_path):
    d = lost(tmp_path / "two.img")
    batch = find_volumes(d, BASE, d.size)
    v = batch.volume(BASE)
    with pytest.raises(ValueError, match="候选卷"):
        guide(d, Request("lost"))
    with pytest.raises(ValueError, match="候选卷"):
        guide(v, Request("deleted"))
    with pytest.raises(ValueError, match="范围"):
        guide(v, Request("lost", entries=(FIRST,)))
    tiny = wizard.candidates(find_volumes(d, 0, d.size, max_bytes=512).report)
    assert (
        tiny["next_actions"] == ["continue_search"]
        and tiny["discovery"]["next_start"] == 512
    )
    with closing(catalog.scan(v)) as scan:
        with pytest.raises(ValueError, match="不匹配"):
            guide(batch.volume(BASE + 65536), Request("lost"), scan=scan)


def test_reject_changed_image(tmp_path):
    d = fixture(tmp_path / "original.img", sample())
    with closing(catalog.scan(d)) as scan:
        d.path.write_bytes(b"old")
        with pytest.raises(ValueError, match="变化"):
            guide(d, Request("deleted", entries=(FIRST,)), scan=scan)


@pytest.mark.parametrize("stage", ["扫描目录", "核对预览", "核对清单"])
def test_cancel_during_work(tmp_path, stage, monkeypatch):
    d = fixture(tmp_path / "cancel.img", sample())
    before = digest(d.path)
    stop = Event()
    closed = []
    close = catalog.Scan.close

    def tracked(scan):
        closed.append(scan)
        close(scan)

    monkeypatch.setattr(catalog.Scan, "close", tracked)

    def progress(label, n):
        if label.startswith(stage):
            stop.set()

    with pytest.raises(CancelledError):
        guide(
            d,
            Request("deleted", preview_offset=FIRST, entries=(FIRST,)),
            cancel=stop,
            progress=progress,
        )
    assert stop.is_set() and digest(d.path) == before
    assert len(closed) == int(stage != "扫描目录")
    for scan in closed:
        with pytest.raises(ValueError, match="已关闭"):
            scan.page(d)
