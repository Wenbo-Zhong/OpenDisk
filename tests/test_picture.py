"""Decode only generated files embedded in ordinary synthetic RAW images."""

from base64 import b64decode
from contextlib import closing
from io import BytesIO
import sys
import struct
import zlib
from threading import Event, Timer
import time
import pytest
from PIL import Image, PngImagePlugin

from opendisk import picture_codec as codec
from opendisk import catalog, image, index_file, picture
from opendisk.picture import check_image
from test_ads import sample as ads, named, ENTRY
from test_deleted_preview import deleted_ntfs, deleted_exfat
from test_exfat import rotate_sum, group
from test_fat import sample as fat, entry
from test_fat_backend import formatted

OFFSET = 25 * 512


def picture_bytes(fmt="PNG", size=(512, 320), mode="RGB", **kwargs):
    buf = BytesIO()
    Image.new(mode, size, 1 if mode == "1" else "#276286").save(buf, fmt, **kwargs)
    return buf.getvalue()


def volume(data, name="photo.png", *, valid=None, first=3):
    count = max(96, (len(data) + 511) // 512 + 4)
    span = (count + 2 + 127) // 128
    heap = 24 + span
    raw = bytearray((heap + count) * 512)
    raw[3:11] = b"EXFAT   "
    raw[510:512] = b"\x55\xaa"
    struct.pack_into("<QIIIII", raw, 72, heap + count, 24, span, heap, count, 2)
    raw[108:111] = bytes([9, 0, 1])
    crc = rotate_sum(
        [x for i, x in enumerate(raw[: 11 * 512]) if i not in (106, 107, 112)], 32
    )
    raw[11 * 512 : 12 * 512] = struct.pack("<I", crc) * 128
    struct.pack_into("<I", raw, 24 * 512 + 8, 0xFFFFFFFF)
    offset = heap * 512
    item = group(name, first, len(data))
    if valid is not None:
        struct.pack_into("<Q", item, 40, valid)
        struct.pack_into("<H", item, 2, rotate_sum(item[:2] + item[4:], 16))
    raw[offset : offset + 96] = item
    raw[offset + 512 : offset + 512 + len(data)] = data
    return raw, offset


def make(path, data, *args, **kwargs):
    raw, offset = volume(data, *args, **kwargs)
    path.write_bytes(raw)
    return image.inspect(path), offset


@pytest.mark.parametrize(
    "fmt,filename,matched",
    [
        ("JPEG", "照片.JPG", True),
        ("PNG", "photo.png", True),
        ("JPEG", "photo.png", False),
        ("PNG", "photo.jpeg", False),
        ("PNG", "noext", None),
    ],
)
def test_full_decode(tmp_path, fmt, filename, matched):
    p = tmp_path / "照片.img"
    payload = picture_bytes(fmt)
    disk, offset = make(p, payload, filename)
    before = p.read_bytes()
    with closing(catalog.scan(disk)) as scan:
        result = check_image(disk, offset, thumbnail=True, scan=scan)
    assert result["status"] == "decoded" and result["format"] == fmt
    assert result["extension_matches"] is matched
    assert result["size"] == result["bytes_read"] == len(payload)
    assert (result["width"], result["height"]) == (512, 320)
    thumb = result["thumbnail"]
    data = b64decode(thumb["base64"], validate=True)
    assert len(data) <= codec.MAX_THUMB
    with Image.open(BytesIO(data)) as im:
        im.load()
        assert im.format == "PNG" and im.size == (256, 160) == (
            thumb["width"],
            thumb["height"],
        )
        assert im.getpixel((10, 10))[3] == 255
    assert before == p.read_bytes()


def test_no_metadata_copy(tmp_path):
    meta = PngImagePlugin.PngInfo()
    meta.add_text("author", "do-not-copy")
    payload = picture_bytes(size=(25, 11), pnginfo=meta)
    result = check_image(*make(tmp_path / "tiny.img", payload), thumbnail=True)
    thumb = result["thumbnail"]
    assert thumb["width"] == 25 and thumb["height"] == 11
    assert b"do-not-copy" not in b64decode(thumb["base64"])


def test_lazy_truncated_jpeg(tmp_path):
    data = picture_bytes("JPEG")[:-180]
    with Image.open(BytesIO(data)) as probe:
        assert probe.format == "JPEG"
        probe.verify()
    with Image.open(BytesIO(data)) as probe, pytest.raises(OSError):
        probe.load()
    report = check_image(
        *make(tmp_path / "truncated.img", data, "x.jpg"), thumbnail=True
    )
    assert report["format"] == "JPEG" and report["status"] == "decode_failed"
    assert report["width"] == 512 and report["thumbnail"] is None
    assert report["bytes_read"] == len(data)


@pytest.mark.parametrize("which", ["crc", "iend", "end", "header", "jpeg_header"])
def test_invalid_encoded(tmp_path, which):
    data = bytearray(picture_bytes())
    if which == "crc":
        data[data.index(b"IDAT") + 6] ^= 1
    if which == "iend":
        data[-1] ^= 1
    if which == "end":
        del data[-12:]
    if which == "header":
        data = codec.PNG
    if which == "jpeg_header":
        data = codec.JPEG
    result = check_image(*make(tmp_path / "bad.img", data), thumbnail=True)
    assert result["status"] == "decode_failed" and result["format"] == picture.identify(
        data
    )
    assert result["thumbnail"] is None


@pytest.mark.parametrize("which", ["bytes", "side", "pixels"])
def test_valid_over_budget(tmp_path, which):
    if which == "bytes":
        data = picture_bytes(size=(1250, 1200), compress_level=0)
        assert len(data) > picture.MAX_INPUT
    elif which == "side":
        data = picture_bytes(size=(codec.MAX_SIDE + 1, 1))
    else:
        data = picture_bytes(size=(4001, 4000), mode="1")
    with Image.open(BytesIO(data)) as ref:
        ref.load()
    result = check_image(*make(tmp_path / "budget.img", data), thumbnail=True)
    assert result["status"] == "not_checked" and result["format"] == "PNG"
    assert result["reason"] == ("input_budget" if which == "bytes" else "pixel_budget")
    assert result["bytes_read"] == (8 if which == "bytes" else len(data))
    assert result["thumbnail"] is None


def test_text_budget(tmp_path):
    meta = PngImagePlugin.PngInfo()
    meta.add_text("comment", "a" * 300000, zip=True)
    data = picture_bytes(pnginfo=meta)
    r = check_image(*make(tmp_path / "meta.img", data))
    assert r["status"] == "not_checked" and r["reason"] == "metadata_budget"


@pytest.mark.parametrize("fmt", ["GIF", "BMP", "text", "empty", "APNG"])
def test_unsupported(tmp_path, fmt):
    if fmt == "APNG":
        data = picture_bytes(
            size=(32, 32),
            save_all=True,
            append_images=[Image.new("RGB", (32, 32), "red")],
        )
    elif fmt == "text":
        data = b"not really a jpeg"
    elif fmt == "empty":
        data = b""
    else:
        data = picture_bytes(fmt, (32, 32))
    result = check_image(
        *make(tmp_path / "other.img", data, "pretend.jpg"), thumbnail=True
    )
    assert result["status"] == "not_checked" and result["thumbnail"] is None
    assert result["reason"] == ("incomplete" if fmt == "empty" else "unsupported")
    assert result["format"] == ("PNG" if fmt == "APNG" else None)


def test_invalid_mapping(tmp_path, monkeypatch):
    def forbidden(*args):
        pytest.fail("decoder must not see invalid mappings")

    monkeypatch.setattr(picture, "_isolated", forbidden)
    p = tmp_path / "bad.img"
    data = picture_bytes()
    result = check_image(*make(p, data, first=2))
    assert result["status"] == "not_checked" and result["reason"] == "invalid_mapping"
    assert result["bytes_read"] == 0
    result = check_image(*make(p, data, valid=24))
    assert (
        result["reason"] == "incomplete"
        and result["format"] == "PNG"
        and result["bytes_read"] == 8
    )
    raw, pos = deleted_ntfs("free")
    run = raw.index(bytes([17, 1, 80, 17, 1, 10, 0]), pos)
    raw[run + 2] = 4
    p.write_bytes(raw)
    assert check_image(image.inspect(p), pos)["reason"] == "invalid_mapping"


@pytest.mark.parametrize("make_deleted", [deleted_ntfs, deleted_exfat])
@pytest.mark.parametrize("state", ["free", "conflict", "unknown"])
def test_deleted_streams(tmp_path, make_deleted, state):
    raw, offset = make_deleted(state)
    p = tmp_path / "delete.img"
    data = picture_bytes("JPEG", (24, 20))
    assert 512 < len(data) <= 1024
    if make_deleted == deleted_ntfs:
        pos = raw.index(struct.pack("<QQQ", 1024, 520, 515), offset)
        struct.pack_into("<QQ", raw, pos + 8, len(data), len(data))
        raw[80 * 512 : 81 * 512] = data[:512]
        raw[90 * 512 : 90 * 512 + len(data) - 512] = data[512:]
    else:
        raw[offset : offset + 96] = group("x.dat", 8, len(data), deleted=True)
        raw[31 * 512 : 31 * 512 + len(data)] = data
    p.write_bytes(raw)
    result = check_image(image.inspect(p), offset, thumbnail=True)
    assert result["deleted"] and result["allocation"]["status"] == state
    if state == "free":
        assert result["format"] == "JPEG" and result["status"] == "decoded"
        assert "不能证明" in result["note"]
    else:
        assert (
            result["status"] == "not_checked"
            and result["reason"] == "allocation_blocked"
        )
        assert result["bytes_read"] == 0 and result["thumbnail"] is None
    assert raw == p.read_bytes()


@pytest.mark.parametrize("is32", [True, False])
@pytest.mark.parametrize("small", [True, False])
def test_deleted_fat_guard(tmp_path, is32, small):
    p = tmp_path / "old.img"
    root = fat(p, is32)
    data = picture_bytes("PNG", (16, 16)) if small else picture_bytes("JPEG")
    with p.open("r+b") as f:
        f.seek(root + 32)
        f.write(entry(b"\xe5EPORT  JPG", 32, 8, len(data)))
        f.seek(root + (6 if is32 else 7) * 512)
        f.write(data)
    result = check_image(image.inspect(p), root + 32, thumbnail=True)
    assert result["deleted"]
    if small:
        assert result["status"] == "decoded" and result["format"] == "PNG"
    else:
        assert result["status"] == "not_checked" and result["reason"] == "incomplete"
        assert result["thumbnail"] is None and result["bytes_read"] <= 512


@pytest.mark.parametrize("typ", [16, 32])
def test_tsk_live(tmp_path, typ):
    p = tmp_path / "fat.img"
    disk, cluster = formatted(p, typ)
    (row,) = catalog.catalog(disk)["files"]
    payload = picture_bytes("PNG", (8, 8))
    with p.open("r+b") as f:
        f.seek(row["entry_offset"] + 28)
        f.write(struct.pack("<I", len(payload)))
        f.seek(0)
        r = catalog.volume_reader(f, disk, None, None)
        for table in [r.table, r.table + (r.fixed[0] - r.table) // 2]:
            f.seek(table + 5 * r.width)
            f.write(bytes([255]) * r.width)
        f.seek(r.data + 3 * cluster)
        f.write(payload)
    result = check_image(image.inspect(p), row["entry_offset"])
    assert result["status"] == "decoded" and result["thumbnail"] is None


def test_resident_fixup_and_stream(tmp_path):
    path = tmp_path / "resident.img"
    data = picture_bytes("JPEG", (16, 16))
    raw = ads("free", [named("preview.jpg", data)])
    path.write_bytes(raw)
    disk = image.inspect(path)
    (item,) = catalog.list_streams(disk, ENTRY)["streams"]
    with closing(catalog.scan(disk)) as scan:
        result = check_image(disk, ENTRY, scan=scan, stream_id=item["stream_id"])
        assert result["status"] == "decoded" and result["stream_name"] == "preview.jpg"
        assert result["deleted"] and result["allocation"]["status"] == "resident"
        assert check_image(disk, ENTRY, scan=scan)["reason"] == "unsupported"
        with pytest.raises(ValueError):
            check_image(disk, ENTRY, scan=scan, stream_id=item["stream_id"] + 1)


def _slow(name):
    return [sys.executable, "-I", "-c", "import time;time.sleep(12)"]


@pytest.mark.parametrize("case", ["before", "during", "timeout"])
def test_cancel_timeout(tmp_path, case, monkeypatch):
    disk, offset = make(tmp_path / "photo.img", picture_bytes())
    stop = Event()
    processes = []
    launch = picture.subprocess.Popen

    def track(*a, **kw):
        processes.append(launch(*a, **kw))
        return processes[-1]

    with monkeypatch.context() as m:
        m.setattr(picture, "_command", _slow)
        m.setattr(picture.subprocess, "Popen", track)
        if case == "before":
            stop.set()
        if case == "during":
            Timer(0.35, stop.set).start()
        if case == "timeout":
            m.setattr(picture, "DECODE_SECONDS", 0.35)
        start = time.monotonic()
        r = check_image(disk, offset, thumbnail=True, cancel=stop)
        assert time.monotonic() - start < 6
        assert r["status"] == "not_checked" and r["thumbnail"] is None
        assert r["reason"] == ("timeout" if case == "timeout" else "cancelled")
    assert len(processes) == int(case != "before") and all(
        p.poll() is not None for p in processes
    )
    assert check_image(disk, offset)["status"] == "decoded"


def test_png_verify_does_not_prove_decodability(tmp_path):
    data = bytearray(picture_bytes())
    tag = data.index(b"IDAT")
    length = struct.unpack_from(">I", data, tag - 4)[0]
    data[tag + 4] ^= 1
    end = tag + 4 + length
    struct.pack_into(">I", data, end, zlib.crc32(data[tag:end]))
    with Image.open(BytesIO(data)) as probe:
        probe.verify()
    with Image.open(BytesIO(data)) as probe, pytest.raises(OSError):
        probe.load()
    r = check_image(*make(tmp_path / "broken.img", data), thumbnail=True)
    assert (
        r["format"] == "PNG"
        and r["status"] == "decode_failed"
        and r["thumbnail"] is None
    )


def test_non_picture_only_reads_signature(tmp_path):
    r = check_image(*make(tmp_path / "not.img", bytes(1 << 20)))
    assert r["reason"] == "unsupported" and r["bytes_read"] == 8


def test_changed_during_check(tmp_path, monkeypatch):
    p = tmp_path / "swap.img"
    disk, offset = make(p, picture_bytes())

    def changed(*args):
        p.write_bytes(b"changed")
        return {"status": "decoded"}

    monkeypatch.setattr(picture, "_isolated", changed)
    with pytest.raises(ValueError, match="变化"):
        check_image(disk, offset)


def test_worker_crash_is_not_damage(tmp_path, monkeypatch):
    monkeypatch.setattr(
        picture,
        "_command",
        lambda name: [sys.executable, "-I", "-c", "import sys; sys.exit(3)"],
    )
    r = check_image(*make(tmp_path / "worker.img", picture_bytes()))
    assert r["status"] == "not_checked" and r["reason"] == "worker_error"


def test_scope_and_index(tmp_path):
    path = tmp_path / "test.img"
    disk, pos = make(path, picture_bytes())
    idx = tmp_path / "img.odix"
    with closing(catalog.scan(disk)) as scan:
        index_file.save(scan, disk, None, idx)
    with closing(index_file.load(disk, None, idx)) as scan:
        assert check_image(disk, pos, scan=scan)["status"] == "decoded"
        with pytest.raises(ValueError):
            check_image(disk, pos + 32, scan=scan)
        other, _ = make(tmp_path / "other.img", picture_bytes())
        with pytest.raises(ValueError):
            check_image(other, pos, scan=scan)
        path.write_bytes(b"changed")
        with pytest.raises(ValueError):
            check_image(disk, pos, scan=scan)
