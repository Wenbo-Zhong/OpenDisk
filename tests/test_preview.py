import json
import struct
import subprocess
import sys
import time
from concurrent.futures import CancelledError
from threading import Event
import pytest

from opendisk import image, catalog
from opendisk.preview import preview
from test_ntfs import sample as ntfs, file
from test_exfat import sample as exfat, group, rotate_sum
from test_fat import sample as fat


def test_ntfs_cli(tmp_path):
    path = tmp_path / "nt.img"
    data = ntfs()
    path.write_bytes(data)
    disk = image.inspect(path)
    (row,) = catalog.catalog(disk, deleted=True)["files"]
    result = json.loads(
        subprocess.check_output(
            [
                sys.executable,
                "-X",
                "utf8",
                "-m",
                "opendisk",
                "preview",
                str(path),
                str(row["entry_offset"]),
            ]
        )
    )
    assert result["text"] == "test" and result["deleted"]
    assert path.read_bytes() == data
    with pytest.raises(ValueError):
        preview(disk, row["entry_offset"] + 1)
    with pytest.raises(ValueError):
        preview(disk, row["entry_offset"], length=4097)
    stop = Event()
    stop.set()
    with pytest.raises(CancelledError):
        preview(disk, row["entry_offset"], cancel=stop)


def fragmented_ntfs(deleted=False):
    data = ntfs()
    a = bytearray(72)
    struct.pack_into("<IIB", a, 0, 128, 72, 1)
    struct.pack_into("<QH", a, 24, 1, 64)
    struct.pack_into("<QQQ", a, 40, 1024, 520, 515)
    a[64:71] = bytes([17, 1, 80, 17, 1, 10, 0])
    data[51 * 512 : 53 * 512] = file(18, "test.bin", flags=int(not deleted), extra=a)
    data[80 * 512 : 81 * 512] = b"a" * 512
    data[90 * 512 : 91 * 512] = b"b" * 512
    return data


def fragmented_exfat():
    raw = exfat()
    entry = group("test.bin", 8, 520)
    entry[33] = 1
    struct.pack_into("<Q", entry, 40, 515)
    struct.pack_into("<H", entry, 2, rotate_sum(entry[:2] + entry[4:], 16))
    raw[26 * 512 : 26 * 512 + 96] = entry
    struct.pack_into("<I", raw, 24 * 512 + 8 * 4, 12)
    struct.pack_into("<I", raw, 24 * 512 + 12 * 4, 0xFFFFFFFF)
    raw[31 * 512 : 32 * 512] = b"a" * 512
    raw[35 * 512 : 36 * 512] = b"b" * 512
    return raw


@pytest.mark.parametrize("deleted", [True, False])
def test_nonresident(tmp_path, deleted):
    data = fragmented_ntfs(deleted)
    path = tmp_path / "big.img"
    path.write_bytes(data)
    disk = image.inspect(path)
    if deleted:
        with pytest.raises(ValueError, match="分配位图"):
            preview(disk, 51 * 512)
    else:
        result = preview(disk, 51 * 512, length=1024)
        assert bytes.fromhex(result["hex"]) == b"a" * 512 + b"bbb" + bytes(5)
        assert result["text"] is None


@pytest.mark.parametrize("is32", [False, True])
def test_fat(tmp_path, is32):
    path = tmp_path / "fat.img"
    root = fat(path, is32, True)
    disk = image.inspect(path)
    with image.open_image(disk) as f:
        r = catalog.volume_reader(f, disk, 1, None)
    with path.open("r+b") as f:
        f.seek(r.data + 6 * 512)
        f.write(b"candidate".ljust(512, b"x"))
        f.seek(r.data + 5 * 512)
        f.write(b"live content")
        f.seek(r.table + 7 * r.width)
        f.write(b"\xff" * r.width)
    disk = image.inspect(path)
    result = preview(disk, root + 32, 1, length=1024)
    assert result["text"].startswith("candidate") and result["bytes_read"] == 512
    assert result["truncated"] and "候选" in result["note"]
    assert preview(disk, root + 512 + 64, 1)["text"] == "live content"
    with path.open("r+b") as f:
        f.seek(r.table + 8 * r.width)
        f.write(b"\xff" * r.width)
    with pytest.raises(ValueError, match="不再标为空闲"):
        preview(image.inspect(path), root + 32, 1)


def test_exfat(tmp_path):
    raw = exfat()
    path = tmp_path / "ex.img"
    path.write_bytes(raw)
    with pytest.raises(ValueError, match="分配位图"):
        preview(image.inspect(path), 26 * 512)
    raw[26 * 512 : 26 * 512 + 96] = group("样例.txt", 8, 600)
    raw[31 * 512 : 31 * 512 + 600] = b"x" * 600
    path.write_bytes(raw)
    result = preview(image.inspect(path), 26 * 512, length=600)
    assert result["text"] == "x" * 600


def test_embedded_preview(tmp_path, monkeypatch):
    wx = pytest.importorskip("wx")
    from opendisk import gui

    app = wx.GetApp() or wx.App(False)
    monkeypatch.setattr(gui.Frame, "reload", lambda self: None)
    path = tmp_path / "dialog.img"
    path.write_bytes(ntfs())
    disk = image.inspect(path)
    frame = gui.Frame()
    frame.disk = disk
    frame.disks = [disk]
    try:
        frame.sources.rebuild()
        frame.select(0)
        frame.browse_files()
        deadline = time.monotonic() + 5
        while frame.records is None and time.monotonic() < deadline:
            app.Yield()
            time.sleep(0.01)
        dialog = frame.records
        assert dialog is not None and frame.tabs.GetSelection() == 1
        frame.query.SetValue("报告")
        app.Yield()
        assert len(dialog.visible) == 1 and dialog.peek.IsEnabled()
        dialog.load_preview()
        deadline = time.monotonic() + 5
        while dialog.pending and time.monotonic() < deadline:
            app.Yield()
            time.sleep(0.01)
        assert "test" in dialog.content.GetValue()
        assert dialog.check.IsEnabled()
        dialog.load_preview(allocation=True)
        deadline = time.monotonic() + 5
        while dialog.pending and time.monotonic() < deadline:
            app.Yield()
            time.sleep(0.01)
        assert "驻留" in dialog.content.GetValue()
        frame.query.SetValue("active")
        app.Yield()
        assert not dialog.check.IsEnabled()
        assert not dialog.content.GetValue()
        dialog.load_preview()
        frame.query.SetValue("missing")
        app.Yield()
        assert not dialog.peek.IsEnabled() and not dialog.content.GetValue()
    finally:
        frame.Close()
        app.Yield()


@pytest.mark.parametrize(
    "make,offset", [(fragmented_ntfs, 51 * 512), (fragmented_exfat, 26 * 512)]
)
def test_stream_interfaces(tmp_path, monkeypatch, make, offset):
    path = tmp_path / "stream.img"
    original = make()
    path.write_bytes(original)
    result = json.loads(
        subprocess.check_output(
            [
                sys.executable,
                "-X",
                "utf8",
                "-m",
                "opendisk",
                "preview",
                str(path),
                str(offset),
                "--length",
                "520",
            ]
        )
    )
    assert result["engine"] == "dissect.util"
    assert bytes.fromhex(result["hex"]) == b"a" * 512 + b"bbb" + bytes(5)
    wx = pytest.importorskip("wx")
    from opendisk import gui

    app = wx.GetApp() or wx.App(False)
    monkeypatch.setattr(gui.Frame, "reload", lambda self: None)
    frame = gui.Frame()

    def wait(done):
        deadline = time.monotonic() + 8
        while not done() and time.monotonic() < deadline:
            app.Yield()
            time.sleep(0.01)
        assert done()

    try:
        frame.disks = [image.inspect(path)]
        frame.sources.rebuild()
        frame.select(0)
        frame.browse_files()
        wait(lambda: frame.records is not None)
        frame.query.SetValue("test.bin")
        app.Yield()
        assert len(frame.records.visible) == 1
        frame.records.load_preview()
        wait(lambda: frame.records.pending is None)
        value = frame.records.content.GetValue()
        assert "Dissect" in value and "520 / 520" in value
        assert "62 62 62 00 00 00 00 00" in value
        assert path.read_bytes() == original
    finally:
        frame.Close()
        app.Yield()
