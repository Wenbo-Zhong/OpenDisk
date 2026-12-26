"""Only disposable ordinary RAW fixtures. No device or external recovery tools."""

from dataclasses import replace
from hashlib import sha256
import os
import struct
from threading import Event
import zlib

import pytest
from opendisk import deep, export, image, picture, picture_codec as codec
from test_picture import picture_bytes
from test_discovery import digest, fixture


PNG = picture_bytes("PNG", (12, 8))
JPEG = picture_bytes("JPEG", (10, 12))
FAKE = codec.PNG + b"0123456789"


def gallery(path):
    return fixture(path, bytes(510) + PNG + JPEG + FAKE + PNG[:-3])


def chunk(tag, data):
    return (
        len(data).to_bytes(4, "big")
        + tag
        + data
        + zlib.crc32(tag + data).to_bytes(4, "big")
    )


def app(data):
    return JPEG[:2] + b"\xff\xe1" + (len(data) + 2).to_bytes(2, "big") + data + JPEG[2:]


def run(d, **kw):
    return deep.scan(d, 0, d.size, **kw).report


def pages(d, **kw):
    token = None
    rows = []
    for _ in range(50):
        report = run(d, checkpoint=token, **kw)
        assert (
            report["bytes_read"] <= report["max_bytes"]
            and report["matched"] <= report["limit"]
        )
        assert report["probe_bytes"] <= deep.PROBE_BYTES
        rows.extend(report["candidates"])
        if report["complete"]:
            assert report["checkpoint"] is report["next_offset"] is None
            return rows
        assert report["next_offset"] > report["batch_start"]
        token = report["checkpoint"]
    pytest.fail("did not finish")


def test_evidence(tmp_path):
    d = gallery(tmp_path / "连续.img")
    before = digest(d.path)
    r = run(d)
    assert r["complete"] and r["matched"] == 4
    assert [row["status"] for row in r["candidates"]] == [
        "decoded",
        "decoded",
        "signature",
        "partial",
    ]
    for row, data, offset in zip(r["candidates"], [PNG, JPEG], [510, 510 + len(PNG)]):
        assert (
            row["offset"] == offset
            and row["size"] == len(data)
            and row["end"] == offset + len(data)
        )
        assert row["sha256"] == sha256(data).hexdigest()
        assert row["exportable"] and not row["overlap"] and row["decode"] == "decoded"
        assert row["structure"] == "passed" and row["signature"] and row["message"]
    assert all(
        not row["exportable"] and row["size"] is None for row in r["candidates"][2:]
    )
    assert before == digest(d.path)


def test_raw_source_reads_only_declared_range(tmp_path, monkeypatch):
    p = tmp_path / "range.img"
    p.write_bytes(bytes(1024) + PNG + JPEG)
    actual = image.read_at
    reads = []

    def guarded(handle, start, n):
        assert 1024 <= start < start + n <= 1024 + len(PNG)
        reads.append(n)
        return actual(handle, start, n)

    monkeypatch.setattr(image, "read_at", guarded)
    d = deep.source(p, 4096)
    result = deep.scan(d, 1024, 1024 + len(PNG)).report
    assert result["matched"] == 1 and sum(reads) == result["bytes_read"] == len(PNG)


def test_decode_busy_and_timeout(tmp_path, monkeypatch):
    d = fixture(tmp_path / "busy.raw", PNG)
    with picture.SLOT, pytest.raises(ValueError, match="任务"):
        run(d)
    monkeypatch.setattr(
        picture, "_isolated", lambda *_: codec.skipped("timeout", "超时")
    )
    row = run(d)["candidates"][0]
    assert (
        row["status"] == "structure"
        and row["decode"] == "not_checked"
        and not row["exportable"]
    )
    assert row["reason"] == "timeout"


@pytest.mark.parametrize(
    "payload,expected",
    [
        (b"noise", "empty"),
        (codec.JPEG + b"\xd9", "signature"),
        (JPEG[:-2], "partial"),
        (PNG[:-8], "partial"),
        (codec.JPEG, "partial"),
        (codec.PNG, "partial"),
        (PNG[:-1] + b"x", "signature"),
        (JPEG[:2] + b"\xff\xe0\x00\x00" + JPEG[2:], "signature"),
        (PNG[:36] + b"fragment" + PNG[36:], "signature"),
        (
            codec.PNG
            + chunk(b"IHDR", PNG[16:29])
            + chunk(b"IDAT", b"broken")
            + chunk(b"IEND", b""),
            "decode_failed",
        ),
        (JPEG[:84] + b"bad" + JPEG[84:], "signature"),
        (codec.JPEG + b"\xd0\xff\xd9", "signature"),
        (codec.JPEG + b"\xfe\xff\xff", "partial"),
        (codec.JPEG + b"\xcc\x00\x02", "unknown"),
    ],
)
def test_bad_and_incomplete(tmp_path, payload, expected):
    d = fixture(tmp_path / "invalid.img", payload)
    r = run(d)
    if expected == "empty":
        assert not r["candidates"]
        return
    row = r["candidates"][0]
    assert row["status"] == expected
    assert not row["exportable"] and row["reason"] and not row["sha256"]
    if expected == "decode_failed":
        assert row["structure"] == "passed" and row["decode"] == "decode_failed"


@pytest.mark.parametrize(
    "payload",
    [
        app(b"EXIF\xff\xd9text"),
        picture_bytes("JPEG", (100, 90), progressive=True),
        PNG[:33] + chunk(b"teSt", b"IEND\xaeB\x60\x82") + PNG[33:],
    ],
)
def test_embedded_end_marker(tmp_path, payload):
    d = fixture(tmp_path / "framed.img", payload + bytes(20))
    row = run(d)["candidates"][0]
    assert row["size"] == len(payload) and row["exportable"]


@pytest.mark.parametrize(
    "payload", [app(PNG), PNG[:33] + chunk(b"teSt", JPEG) + PNG[33:]]
)
def test_nested_overlaps_across_checkpoints(tmp_path, payload):
    d = fixture(tmp_path / "nested.img", payload)
    rows = pages(d, limit=1)
    assert rows == run(d)["candidates"] and len(rows) == 2
    assert all(
        r["overlap"] and not r["exportable"] and r["status"] == "decoded" for r in rows
    )
    assert not deep.scan(d, 0, d.size).spans


def test_all_boundary_splits(tmp_path):
    # Both signatures, including every split point, cross I/O and batch boundaries.
    raw = bytearray()
    for data in (PNG, JPEG):
        for split in range(1, 8 if data == PNG else 3):
            raw.extend(bytes(1536 - len(raw) % 1536 - split))
            raw.extend(data)
    d = fixture(tmp_path / "splits.img", raw)
    rows = pages(d, max_bytes=1536, limit=2)
    assert rows == pages(d)
    assert len(rows) == 9 and len({r["offset"] for r in rows}) == 9
    assert all(r["exportable"] for r in rows)


def test_lookahead_and_read_accounting(tmp_path, monkeypatch):
    data = bytes(deep.BLOCK - 2) + PNG + JPEG + bytes(2000)
    d = fixture(tmp_path / "guard.img", data)
    orig = image.read_at
    reads = []

    def logged(f, pos, count):
        reads.append((pos, count))
        return orig(f, pos, count)

    monkeypatch.setattr(image, "read_at", logged)
    r = deep.scan(d, 35, len(data) - 50, max_bytes=deep.BLOCK + 100).report
    assert sum(n for _, n in reads) == r["bytes_read"] == deep.BLOCK + 100
    assert (
        min(i for i, _ in reads) == 35
        and max(i + n for i, n in reads) <= 35 + deep.BLOCK + 100
    )
    assert r["candidates"][0]["offset"] == deep.BLOCK - 2
    assert r["pending"]["offset"] == r["next_offset"] == deep.BLOCK - 2 + len(PNG)
    second = deep.scan(d, 35, len(data) - 50, checkpoint=r["checkpoint"]).report
    assert second["candidates"][0]["format"] == "JPEG" and second["complete"]


def test_small_budget_cannot_silently_skip(tmp_path):
    d = fixture(tmp_path / "long.img", JPEG + bytes(512))
    r = run(d, max_bytes=512)
    assert r["pending"]["offset"] == 0 and not r["matched"] and r["next_offset"] == 0
    assert r["stop_reason"] == "increase_budget"
    assert run(d, checkpoint=r["checkpoint"])["candidates"] == run(d)["candidates"]


def test_budget_not_truncation(tmp_path):
    d = fixture(tmp_path / "limit.img", picture_bytes("PNG", (16385, 1)))
    row = run(d)["candidates"][0]
    assert row["structure"] == "passed" and row["decode"] == "not_checked"
    assert row["reason"] == "pixel_budget" and not row["exportable"]
    raw = PNG[:33] + chunk(b"teSt", bytes(codec.MAX_INPUT)) + PNG[33:]
    d = fixture(tmp_path / "oversize.img", raw)
    row = run(d)["candidates"][0]
    assert row["reason"] == "input_budget" and row["status"] == "unknown"


def test_four_decodes(tmp_path):
    d = fixture(tmp_path / "many.img", PNG * 5)
    r = run(d)
    assert r["matched"] == 4 and r["stop_reason"] == "decode_limit"
    assert run(d, checkpoint=r["checkpoint"])["matched"] == 1


def test_dense_invalid(tmp_path):
    d = fixture(tmp_path / "dense.img", FAKE * 140)
    r = run(d, limit=100)
    assert r["matched"] == 100 and r["stop_reason"] == "hit_limit"
    assert [v["offset"] for v in pages(d, limit=100)] == list(
        range(0, d.size, len(FAKE))
    )


def test_probe_limit(tmp_path):
    d = fixture(tmp_path / "probes.img", FAKE * 6 + bytes(5 << 20))
    r = run(d)
    assert r["stop_reason"] == "probe_budget"
    assert [v["offset"] for v in pages(d)] == [i * len(FAKE) for i in range(6)]


@pytest.mark.parametrize(
    "change",
    [
        "bytes",
        "mtime_restored",
        "replaced",
        "path",
        "sector",
        "start",
        "end",
        "checksum",
        "padding",
        "version",
        "offset",
        "cover",
    ],
)
def test_checkpoint_reject(tmp_path, change):
    d = gallery(tmp_path / "resume.img")
    r = run(d, limit=1)
    token = r["checkpoint"]
    p = d.path
    start, end = 0, d.size
    if change in ("bytes", "mtime_restored"):
        st = p.stat()
        with p.open("r+b") as f:
            f.write(b"z")
        if change == "mtime_restored":
            os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns))
        d = image.inspect(p)
    if change in ("path", "replaced"):
        other = tmp_path / "other.img"
        other.write_bytes(p.read_bytes())
        if change == "replaced":
            other.replace(p)
            d = image.inspect(p)
        else:
            d = image.inspect(other)
    if change == "sector":
        d = replace(d, sector=4096)
    if change == "start":
        start = 2
    if change == "end":
        end -= 1
    if change == "checksum":
        token = "0" + token[1:]
    if change == "padding":
        token += "00"
    if change in ("version", "offset", "cover"):
        buf = bytearray.fromhex(token)[:-32]
        if change == "version":
            buf[3] = 50
        else:
            struct.pack_into("<Q", buf, 20 if change == "offset" else 28, end + 1)
        token = (buf + sha256(buf).digest()).hex()
    with pytest.raises(ValueError, match="检查点"):
        deep.scan(d, start, end, checkpoint=token)


def test_change_during_scan(tmp_path):
    d = gallery(tmp_path / "changed.img")

    def update(n, total):
        if n == total:
            d.path.write_bytes(bytes(d.size))

    with pytest.raises(ValueError, match="变化"):
        run(d, progress=update)


@pytest.mark.parametrize("when", ["before", "read", "decode"])
def test_cancellation_commits_whole_hits(tmp_path, monkeypatch, when):
    d = gallery(tmp_path / "cancel.img")
    expected = run(d)["candidates"]
    stop = Event()
    if when == "before":
        stop.set()

    def progress(n, total):
        if when == "read" and n:
            stop.set()

    original = picture._isolated

    def hook(data, thumbnail, cancel):
        if when == "decode" and data.startswith(codec.JPEG) and cancel:
            stop.set()
        return original(data, thumbnail, cancel)

    monkeypatch.setattr(picture, "_isolated", hook)
    r = run(d, cancel=stop, progress=progress)
    assert r["cancelled"] and r["checkpoint"] and not r["complete"]
    assert r["matched"] == int(when == "decode")
    assert (
        r["candidates"] + run(d, checkpoint=r["checkpoint"])["candidates"] == expected
    )


@pytest.mark.parametrize(
    "values",
    [
        dict(start=-1),
        dict(end=5000),
        dict(start=100, end=100),
        dict(limit=101),
        dict(limit=0),
        dict(max_bytes=511),
        dict(max_bytes=deep.MAX_BYTES + 1),
        dict(checkpoint=""),
        dict(checkpoint="not a file"),
        dict(start=True),
        dict(end=1.5),
        dict(limit=True),
    ],
)
def test_bounds(tmp_path, values):
    d = gallery(tmp_path / "bounds.img")
    with pytest.raises(ValueError):
        deep.scan(d, **{"start": 0, "end": d.size, **values})


def test_controlled_export(tmp_path):
    d = gallery(tmp_path / "source.img")
    before = digest(d.path)
    out = tmp_path / "target"
    out.mkdir()
    batch = deep.scan(d, 0, d.size)
    entries = [r["offset"] for r in batch.report["candidates"]] + [55]
    plan = export.preflight(d, entries, destination=out, carved=batch)
    assert plan.report["counts"]["ready"] == 2 and plan.report["counts"]["skipped"] == 3
    assert export.execute(plan, "wrong")["counts"]["success"] == 0
    assert not list(out.iterdir())
    p = out / batch.spans[510].name
    p.write_bytes(b"keep")
    report = export.execute(plan, plan.token())
    assert report["partial"] and report["counts"]["success"] == 1
    assert (
        p.read_bytes() == b"keep"
        and (out / batch.spans[510 + len(PNG)].name).read_bytes() == JPEG
    )
    assert digest(d.path) == before


def test_forged_row_and_stale_source(tmp_path):
    d = gallery(tmp_path / "image.img")
    out = tmp_path / "out"
    out.mkdir()
    batch = deep.scan(d, 0, d.size)
    batch.report["candidates"][2].update(exportable=True, offset=7, size=9999999)
    plan = export.preflight(d, [7, 510], carved=batch, destination=out)
    assert plan.report["counts"]["skipped"] == 1
    d.path.write_bytes(bytes(d.size))
    assert not export.execute(plan, plan.token())["counts"]["success"]
    assert not list(out.iterdir())
