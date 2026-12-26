"""0.9.6. Only disposable ordinary synthetic images and metadata snapshots."""

from concurrent.futures import CancelledError
from contextlib import closing
from datetime import datetime
from hashlib import sha256
import json
import struct

import pytest

from opendisk import catalog, image, index_file, search, fat, ntfs
from opendisk.search import FileQuery
from test_exfat import group, rotate_sum, sample as exfat
from test_ntfs import sample as ntfs_data, file, resident
from test_fat import sample as fat_sample
from test_scan_index import many
from test_ads import sample as ads, ENTRY

DOS = (44 << 25) | (2 << 21) | (29 << 16) | (23 << 11) | (59 << 5) | 29
DAY = "2024-02-29"
TICKS = (datetime(2024, 2, 29) - datetime(1601, 1, 1)).days * 86400 * 10**7


def tree(path):
    raw = ntfs_data()
    si = bytearray(48)
    struct.pack_into("<Q", si, 8, TICKS + 2)
    for number, parent, flags, name in [
        (16, 5, 3, "文档"),
        (17, 16, 0, "Été_%报告.Txt"),
        (18, 5, 1, "Été_%报告.Txt"),
        (19, 5, 1, "E\u0301te\u0301_%报告.TXT"),
    ]:
        extra = resident(128, b"test") if flags != 3 else b""
        if number == 17:
            extra += resident(16, si)
        r = file(number, name, parent, flags, extra)
        if number != 19:
            struct.pack_into("<Q", r, 56 + 24 + 16, TICKS + 1)
        for k in range(2):
            pos = 2 * number + k
            start = (pos + 4 if pos < 35 else pos + 15) * 512
            raw[start : start + 512] = r[k * 512 : k * 512 + 512]
    path.write_bytes(raw)
    return image.inspect(path)


def query(scan, disk, **kwargs):
    return scan.page(disk, options=FileQuery(**kwargs), details=True)["files"]


def test_unicode_tree(tmp_path, monkeypatch):
    disk = tree(tmp_path / "t.img")
    with closing(catalog.scan(disk)) as scan:
        monkeypatch.setattr(ntfs.Reader, "records", lambda *_: pytest.fail("rescanned"))
        (folder,) = query(scan, disk, parent="/", kind="directory", group="linked")
        assert folder["name"] == "文档"
        (inside,) = query(scan, disk, parent=folder["path"], group="linked")
        assert inside["modified"] == DAY + "T00:00:00.0000002"
        assert (
            inside["modified_source"] == "$STANDARD_INFORMATION"
            and inside["utc_offset_minutes"] == 0
        )
        assert inside["deleted"] and inside["entry_offset"] == 38 * 512
        assert query(scan, disk, parent="/文", recursive=True) == []
        exact = query(
            scan, disk, name="été_%", extension="tXt", kind="file", sort="name"
        )
        assert (
            len(exact) == 3
            and exact[0] == inside
            and exact[1]["name"] == inside["name"]
        )
        assert exact[1]["modified_source"] == "$FILE_NAME"
        assert len({r["entry_offset"] for r in exact}) == 3
        assert query(scan, disk, name="%", exclude="Été") == []
        assert query(scan, disk, name="%_") == []
        assert not query(scan, disk, name="' OR 1=1 --")
        assert not query(scan, disk, name="文档", kind="file")
        assert query(
            scan, disk, modified_from=DAY, modified_to=DAY, kind="file", sort="modified"
        ) == [exact[1], inside]
        assert query(scan, disk, time_state="unknown") == [exact[2]]
        for desc in (True, False):
            assert query(scan, disk, sort="modified", descending=desc)[-1] == exact[2]
        assert scan.page(
            disk,
            contains="ÉTÉ",
            minimum=4,
            deleted=True,
            options=FileQuery(
                parent="/",
                recursive=True,
                name="报告",
                exclude="副本",
                extension=".TXT",
                kind="file",
                max_size=4,
                time_state="zoned",
                modified_from=DAY,
                modified_to=DAY,
            ),
        )["files"] == [inside]


def test_orphan_group(tmp_path):
    raw = ntfs_data(stale=True)
    raw[36 * 512 : 38 * 512] = file(16, "[未关联]", flags=3, seq=2)
    raw[51 * 512 : 53 * 512] = file(18, "报告.txt", 16, extra=resident(128, b"top"))
    struct.pack_into("<H", raw, 51 * 512 + 56 + 24 + 6, 2)
    p = tmp_path / "orphan.img"
    p.write_bytes(raw)
    disk = image.inspect(p)
    idx = tmp_path / "group.odix"
    with closing(catalog.scan(disk)) as s:
        index_file.save(s, disk, None, idx)
    with closing(index_file.load(disk, None, idx)) as s:
        a, b = [
            query(s, disk, group=g, parent=search.ORPHANS)[0]
            for g in ("linked", "unlinked")
        ]
        assert a["path"] == b["path"] == "/[未关联]/报告.txt"
        assert (
            not a["unlinked"]
            and b["unlinked"]
            and a["entry_offset"] != b["entry_offset"]
        )


@pytest.mark.parametrize(
    "zone,minutes",
    [(0, None), (1, None), (128, 0), (160, 480), (234, -330), (192, -960), (191, 945)],
)
def test_exfat_timezone(tmp_path, zone, minutes):
    raw = exfat()
    item = group("报告.txt", 8, 42)
    struct.pack_into("<I", item, 12, DOS)
    item[21] = 199
    item[23] = zone
    struct.pack_into("<H", item, 2, rotate_sum(item[:2] + item[4:], 16))
    raw[26 * 512 : 26 * 512 + 96] = item
    path = tmp_path / "e.img"
    path.write_bytes(raw)
    d = image.inspect(path)
    idx = tmp_path / "e.odix"
    with closing(catalog.scan(d)) as scan:
        index_file.save(scan, d, None, idx)
    with closing(index_file.load(d, None, idx)) as scan:
        (row,) = query(
            scan,
            d,
            parent="/归档",
            modified_from=DAY,
            modified_to=DAY,
            time_state="unzoned" if minutes is None else "zoned",
        )
        assert row["modified"] == DAY + "T23:59:59.9900000"
        assert (
            row["utc_offset_minutes"] == minutes and row["modified_source"] == "exFAT"
        )
        assert not query(scan, d, modified_from="2024-03-01")
        assert not query(scan, d, modified_to="2024-02-28")
        assert ("时区未知" in search.time_label(row)) == (minutes is None)
        assert len(query(scan, d, time_state="unknown")) == 1


@pytest.mark.parametrize("is32", [True, False])
def test_fat_clock(tmp_path, is32):
    path = tmp_path / "a.img"
    root = fat_sample(path, is32)
    with path.open("r+b") as f:
        f.seek(root + 32 + 22)
        f.write(struct.pack("<I", DOS))
    disk = image.inspect(path)
    with closing(catalog.scan(disk)) as scan:
        (row,) = query(scan, disk, time_state="known")
        assert row["modified"] == DAY + "T23:59:58.0000000"
        assert row["utc_offset_minutes"] is None and row["modified_source"] == "FAT"
        assert not query(scan, disk, time_state="zoned")
        assert not query(scan, disk, modified_from=DAY, exclude="port")
        assert len(query(scan, disk, time_state="unknown")) == 2


@pytest.mark.parametrize(
    "value,centis",
    [
        (0, 0),
        (DOS & ~(15 << 21), 0),
        (DOS & ~(31 << 16), 0),
        (DOS + (1 << 16), 0),
        (DOS + 1, 0),
        (DOS, 200),
    ],
)
def test_invalid_time(value, centis):
    assert search.dos_modified(value, centis, 128) == search.UNKNOWN
    assert search.ntfs_modified(0, 2**63 - 1) == search.UNKNOWN


@pytest.mark.parametrize(
    "bad",
    [
        dict(parent="x"),
        dict(parent="/dir/"),
        dict(parent="//"),
        dict(recursive=True),
        dict(extension="..log"),
        dict(max_size=-1),
        dict(modified_from="2023-02-29"),
        dict(modified_from="20241212"),
        dict(modified_from=DAY, modified_to="2020-01-01"),
        dict(time_state="unknown", modified_to=DAY),
        dict(sort="size;DROP"),
        dict(name="x" * 257),
        dict(group="deleted"),
    ],
)
def test_bad_query(bad):
    with pytest.raises(ValueError):
        FileQuery(**bad)


def test_one_walk_ties_cancel(tmp_path, monkeypatch):
    p = tmp_path / "ties.img"
    many(p)
    with p.open("r+b") as f:
        for i in range(600):
            f.seek(21 * 512 + i * 32 + 22)
            f.write(struct.pack("<IHI", DOS, 8, 4))
    disk = image.inspect(p)
    original = fat.Reader.records
    calls = []

    def counted(reader):
        calls.append(1)
        yield from original(reader)

    monkeypatch.setattr(fat.Reader, "records", counted)
    opts = FileQuery(
        parent="/",
        extension=".TxT",
        max_size=4,
        modified_from=DAY,
        modified_to=DAY,
        sort="size",
        descending=True,
    )
    idx = tmp_path / "ties.odix"
    with closing(catalog.scan(disk)) as scan:
        expected = scan.page(disk, limit=600, details=True)["files"]
        assert len(expected) == 600

        class Interrupt:
            ticks = 0

            def is_set(self):
                self.ticks += 1
                return self.ticks >= 3

        with pytest.raises(CancelledError):
            scan.page(disk, options=opts, cancel=Interrupt())
        pages = [
            scan.page(disk, options=opts, limit=25, skip=i, minimum=4)
            for i in range(0, 600, 25)
        ]
        assert [r for page in pages for r in page["files"]] == expected
        assert [page["next_skip"] for page in pages] == [*range(25, 600, 25), None]
        assert len({r["entry_offset"] for r in expected}) == 600
        index_file.save(scan, disk, None, idx)
    with closing(index_file.load(disk, None, idx)) as scan:
        assert query(scan, disk, sort="modified", descending=True) == expected[:500]
        assert scan.page(disk, options=opts, skip=500)["files"] == expected[500:]
    assert calls == [1]


def rewrite(idx, change):
    objects = [json.loads(line) for line in idx.read_bytes().splitlines()[:-1]]
    change(objects)
    data = b"".join(index_file._line(o) for o in objects)
    idx.write_bytes(data + index_file._line(sha256(data).hexdigest()))


def test_legacy_no_rescan(tmp_path, monkeypatch):
    disk = tree(tmp_path / "tree.img")
    idx = tmp_path / "old.odix"
    with closing(catalog.scan(disk)) as s:
        index_file.save(s, disk, None, idx)

    def downgrade(objects):
        objects[0].update(format="OpenDisk-directory-1", reader="0.9.4")
        for row in objects[1:]:
            del row[5:9]

    rewrite(idx, downgrade)
    monkeypatch.setattr(ntfs.Reader, "records", lambda *_: pytest.fail("rescanned"))
    with closing(index_file.load(disk, None, idx)) as s:
        assert s.legacy and len(query(s, disk, time_state="unknown")) == 4
        assert not query(s, disk, modified_to=DAY)
        rows = query(
            s, disk, parent="/文档", name="É", extension="TXT", time_state="unknown"
        )
        assert len(rows) == 1 and rows[0]["modified"] is None
        assert "旧索引" in s.page(disk, details=True)["note"]
        copy = tmp_path / "copy.odix"
        index_file.save(s, disk, None, copy)
        assert copy.read_bytes() == idx.read_bytes()


@pytest.mark.parametrize(
    "field,value",
    [
        (5, "2024-02-30T00:00:00.0000000"),
        (5, None),
        (6, 1),
        (6, False),
        (7, "FAT"),
        (8, 1),
        (8, True),
    ],
)
def test_bad_metadata(tmp_path, field, value):
    disk = tree(tmp_path / "tree.img")
    idx = tmp_path / "broken.odix"
    with closing(catalog.scan(disk)) as s:
        index_file.save(s, disk, None, idx)
    rewrite(idx, lambda data: data[1].__setitem__(field, value))
    with pytest.raises(ValueError, match="损坏"):
        index_file.load(disk, None, idx)


@pytest.mark.parametrize("sort", list(search.SORT_KEYS))
@pytest.mark.parametrize("descending", [True, False])
def test_every_order_with_ties(tmp_path, sort, descending):
    disk = tree(tmp_path / "sort.img")
    options = FileQuery(sort=sort, descending=descending)
    with closing(catalog.scan(disk)) as s:
        rows = s.page(disk, details=True)["files"]

        def key(row):
            if sort == "scan":
                return rows.index(row)
            if sort == "extension":
                return (
                    search.fold(row["name"].rpartition(".")[-1])
                    if "." in row["name"]
                    else ""
                )
            if sort in ("name", "path"):
                return search.fold(row[sort])
            return row[sort]

        expected = sorted(
            [r for r in rows if key(r) is not None], key=key, reverse=descending
        )
        expected.extend(r for r in rows if key(r) is None)
        actual = [
            s.page(disk, options=options, details=True, limit=1, skip=i)["files"][0]
            for i in range(4)
        ]
        assert actual == expected


def test_changed_source_rejects_tree_and_filter(tmp_path):
    p = tmp_path / "same.img"
    d = tree(p)
    with closing(catalog.scan(d)) as s:
        p.write_bytes(b"changed")
        for criteria in (
            dict(parent="/", kind="directory"),
            dict(name="été", modified_from=DAY),
        ):
            with pytest.raises(ValueError):
                query(s, d, **criteria)


def test_search_then_streams(tmp_path):
    path = tmp_path / "ads.img"
    path.write_bytes(ads("free"))
    disk = image.inspect(path)
    with closing(catalog.scan(disk)) as scan:
        (row,) = query(scan, disk, extension="bin", name="Sample", time_state="unknown")
        assert row["entry_offset"] == ENTRY
        streams = catalog.list_streams(disk, ENTRY)["streams"]
        assert len({r["stream_id"] for r in streams}) == 2
