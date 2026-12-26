"""0.9.4 acceptance cases on disposable ordinary images only."""

from concurrent.futures import CancelledError, ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from hashlib import sha256
import json
import os
import struct
from threading import Event

import pytest

from opendisk import catalog, fat, image, index_file
from test_fat import sample as fat_sample, entry
from test_ntfs import sample as ntfs
from test_exfat import sample as exfat
from test_ads import sample as ads, ENTRY


def many(path, n=600):
    root = fat_sample(path)
    with path.open("r+b") as stream:
        stream.seek(17)
        stream.write(struct.pack("<H", 1024))
        stream.seek(root)
        for i in range(n):
            name = f"F{i:07}TXT".encode()
            if i % 3 == 1:
                name = b"\xe5" + name[1:]
            stream.write(entry(name, 32, 8, i))
        stream.write(bytes(32))


def fixture(path, fs, partition):
    if fs.startswith("FAT"):
        fat_sample(path, fs == "FAT32", partition)
    else:
        data = (ntfs if fs == "NTFS" else exfat)()
        if partition:
            mbr = bytearray(4096)
            mbr[510:512] = b"\x55\xaa"
            struct.pack_into("<B3xII", mbr, 450, 7, 8, len(data) // 512)
            data = mbr + data
        path.write_bytes(data)
    return image.inspect(path)


@pytest.mark.parametrize("fs", ["FAT16", "FAT32", "exFAT", "NTFS"])
@pytest.mark.parametrize("partition", [False, True])
def test_round_trip(tmp_path, fs, partition, monkeypatch):
    path = tmp_path / "image.raw"
    disk = fixture(path, fs, partition)
    original = sha256(path.read_bytes()).digest()
    part = 1 if partition else None
    idx = tmp_path / "镜像 中文.odix"
    queries = [{}, dict(contains="TXT", minimum=2, deleted=True), dict(limit=1, skip=1)]
    pages = [catalog.catalog(disk, part, **q) for q in queries]
    with closing(catalog.scan(disk, part)) as session:
        assert [session.page(disk, part, **q) for q in queries] == pages
        assert session.info["filesystem"] == fs
        assert session.info["metadata_bytes"] > 0
        index_file.save(session, disk, part, idx)
    with image.open_image(disk) as f:
        reader = type(catalog.volume_reader(f, disk, part, None))

    def forbid(*args):
        pytest.fail("Reopening the index must not walk directories")

    monkeypatch.setattr(reader, "records", forbid)
    with closing(index_file.load(image.inspect(path), part, idx)) as restored:
        assert restored.summary()["loaded"]
        assert [restored.page(disk, part, **q) for q in queries] == pages
    assert original == sha256(path.read_bytes()).digest()


def test_paging_one_walk(tmp_path, monkeypatch):
    path = tmp_path / "many.img"
    many(path)
    disk = image.inspect(path)
    original = fat.Reader.records
    calls = []

    def counted(reader):
        calls.append(1)
        yield from original(reader)

    monkeypatch.setattr(fat.Reader, "records", counted)
    with closing(catalog.scan(disk)) as result, ThreadPoolExecutor(3) as pool:
        pages = list(
            pool.map(lambda i: result.page(disk, skip=i * 25, limit=25), range(24))
        )
        assert [p["next_skip"] for p in pages] == list(range(25, 600, 25)) + [None]
        rows = [r for p in pages for r in p["files"]]
        assert [r["size"] for r in rows] == list(range(600))
        assert len({r["entry_offset"] for r in rows}) == 600
        assert (
            result.page(disk, deleted=True, contains=".TxT", minimum=300)["matched"]
            == 100
        )
        assert result.page(disk, limit=1000)["files"] == rows
        assert calls == [1]
    with pytest.raises(ValueError, match="关闭"):
        result.page(disk)


def test_same_size_timestamp_change(tmp_path):
    path = tmp_path / "test.img"
    fat_sample(path)
    disk = image.inspect(path)
    idx = tmp_path / "old.odix"
    with closing(catalog.scan(disk)) as scan:
        index_file.save(scan, disk, None, idx)
        with pytest.raises(ValueError, match="不匹配"):
            scan.page(image.inspect(path, 4096))
    before = path.stat()
    with path.open("r+b") as f:
        f.seek(-1, os.SEEK_END)
        f.write(b"!")
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert image.inspect(path).identity == disk.identity
    with pytest.raises(ValueError, match="指纹"):
        index_file.load(disk, None, idx)


def test_prevent_binding_stale_rows_to_new_content(tmp_path):
    path = tmp_path / "changed.img"
    root = fat_sample(path)
    disk = image.inspect(path)
    stamp = path.stat()
    output = tmp_path / "stale.odix"
    with closing(catalog.scan(disk)) as result:
        with path.open("r+b") as f:
            f.seek(root)
            f.write(b"NEW0")
        os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        assert image.inspect(path).identity == disk.identity
        with pytest.raises(ValueError, match="元数据已变化"):
            index_file.save(result, disk, None, output)
        assert not output.exists()


def test_scope_and_no_overwrite(tmp_path):
    path = tmp_path / "one.img"
    fat_sample(path, partition=True)
    disk = image.inspect(path)
    idx = tmp_path / "test.odix"
    original = path.read_bytes()
    with closing(catalog.scan(disk, 1)) as scan:
        index_file.save(scan, disk, 1, idx)
        saved = idx.read_bytes()
        for p in (path, idx):
            with pytest.raises(ValueError, match="已存在"):
                index_file.save(scan, disk, 1, p)
        assert idx.read_bytes() == saved and path.read_bytes() == original
        for d, part in ((disk, None), (replace(disk, sector=4096), 1)):
            with pytest.raises(ValueError, match="不匹配"):
                index_file.load(d, part, idx)
        replacement = tmp_path / "swap.img"
        replacement.write_bytes(original)
        replacement.replace(path)
        with pytest.raises(ValueError, match="变化"):
            scan.page(disk, 1)
        with pytest.raises(ValueError, match="不匹配"):
            index_file.load(image.inspect(path), 1, idx)


@pytest.mark.parametrize(
    "change",
    [
        "truncated",
        "tamper",
        "version",
        "schema",
        "offset",
        "oversize",
        "cluster",
        "trailer",
        "negative",
        "table",
        "duplicate",
        "large_file",
        "device",
    ],
)
def test_corrupt_snapshot(tmp_path, change):
    path = tmp_path / "test.img"
    disk = fixture(path, "FAT16", False)
    idx = tmp_path / "bad.odix"
    with closing(catalog.scan(disk)) as scan:
        index_file.save(scan, disk, None, idx)
    before = idx.read_bytes()
    objs = list(map(json.loads, before.splitlines()[:-1]))
    if change == "version":
        objs[0]["reader"] = "obsolete"
    if change == "schema":
        objs[0]["info"]["unexpected"] = 0
    if change == "offset":
        objs[1][-1] = disk.size
    if change == "oversize":
        objs[1][0] = "/" + "a" * 4096
    if change == "cluster":
        objs[1][3] = True
    if change == "negative":
        objs[1][4] = -1
    if change == "duplicate":
        objs[2][-1] = objs[1][-1]
    payload = b"".join(map(index_file._line, objs))
    idx.write_bytes(payload + index_file._line(sha256(payload).hexdigest()))
    if change == "truncated":
        idx.write_bytes(before[:-1])
    if change == "tamper":
        idx.write_bytes(before.replace(b"DOCS", b"FAKE"))
    if change == "trailer":
        idx.write_bytes(before + b"AB")
    if change == "table":
        idx.write_bytes(b"SQLite format 3\0" + bytes(128))
    if change == "large_file":
        with idx.open("wb") as f:
            f.truncate(index_file.MAX_FILE + 1)
    if change == "device":
        if os.name != "nt":
            pytest.skip("Windows device syntax")
        # Reject the syntax before any stat or open.
        idx = r"\\.\folder\bad.odix"
    with pytest.raises(ValueError):
        index_file.load(disk, None, idx)


def test_interruption_and_race(tmp_path):
    path = tmp_path / "many.img"
    many(path)
    disk = image.inspect(path)
    stop = Event()

    def cancel_when(stage):
        def progress(label, n):
            if label.startswith(stage):
                stop.set()

        return progress

    with pytest.raises(CancelledError):
        catalog.scan(disk, cancel=stop, progress=cancel_when("建立"))
    idx = tmp_path / "test.odix"
    with closing(catalog.scan(disk)) as scan:
        for stage in ("校验", "保存"):
            stop.clear()
            with pytest.raises(CancelledError):
                index_file.save(
                    scan, disk, None, idx, cancel=stop, progress=cancel_when(stage)
                )
            assert not idx.exists() and not list(tmp_path.glob(".odix-*"))

        def race(label, n):
            if label.startswith("保存") and not idx.exists():
                idx.write_bytes(b"keep")

        with pytest.raises(FileExistsError):
            index_file.save(scan, disk, None, idx, progress=race)
        assert idx.read_bytes() == b"keep"
        other = tmp_path / "ok.odix"
        index_file.save(scan, disk, None, other)
        stop.clear()
        with pytest.raises(CancelledError):
            index_file.load(
                disk, None, other, cancel=stop, progress=cancel_when("校验")
            )
        assert scan.page(disk)["matched"] == 600


def test_partial_and_invalid(tmp_path):
    data = ntfs()
    pos = data.index(bytes([17, 35, 4, 17, 5, 46, 0]))
    struct.pack_into("<QQ", data, pos - 16, 22 * 1024, 22 * 1024)
    path = tmp_path / "partial.img"
    path.write_bytes(data)
    disk = image.inspect(path)
    idx = tmp_path / "partial.odix"
    with closing(catalog.scan(disk)) as scan:
        index_file.save(scan, disk, None, idx)
    with closing(index_file.load(disk, None, idx)) as scan:
        assert scan.summary()["partial_reason"]
        assert scan.page(disk)["partial"] and not scan.page(disk)["truncated"]


def test_recheck_stream_after_load(tmp_path):
    from opendisk.preview import preview

    path = tmp_path / "streams.img"
    path.write_bytes(ads("conflict"))
    disk = image.inspect(path)
    idx = tmp_path / "test.odix"
    with closing(catalog.scan(disk)) as scan:
        index_file.save(scan, disk, None, idx)
    with closing(index_file.load(disk, None, idx)) as scan:
        row = scan.page(disk, contains="sample.bin")["files"][0]
        assert row["entry_offset"] == ENTRY
        assert preview(disk, ENTRY)["text"] == "public"
        key = catalog.list_streams(disk, ENTRY)["streams"][1]["stream_id"]
        with pytest.raises(ValueError):
            preview(disk, ENTRY, stream_id=key)


def test_deleted_fat_stays_in_first_cluster(tmp_path):
    from opendisk.preview import preview

    path, idx = tmp_path / "fat.img", tmp_path / "fat.odix"
    root = fat_sample(path)
    disk = image.inspect(path)
    with closing(catalog.scan(disk)) as scan:
        index_file.save(scan, disk, None, idx)
    with closing(index_file.load(disk, None, idx)) as scan:
        row = scan.page(disk, deleted=True)["files"][0]
        assert row["entry_offset"] == root + 32
        assert preview(disk, root + 32, length=4096)["bytes_read"] == 512
        with pytest.raises(ValueError):
            preview(disk, root + 32, file_offset=512)


def test_invalid_count_survives_load(tmp_path):
    path, idx = tmp_path / "ex.img", tmp_path / "ex.odix"
    data = exfat()
    data[26 * 512 + 66] ^= 1
    path.write_bytes(data)
    disk = image.inspect(path)
    with closing(catalog.scan(disk)) as scan:
        index_file.save(scan, disk, None, idx)
    with closing(index_file.load(disk, None, idx)) as scan:
        assert scan.page(disk)["invalid"] == 1
