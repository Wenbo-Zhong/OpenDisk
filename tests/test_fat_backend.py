"""Use formatted ordinary files with two non-adjacent data clusters."""

import time
import pytest
from pyfatfs.PyFat import PyFat
from pyfatfs.EightDotThree import EightDotThree
from pyfatfs.FATDirectoryEntry import make_lfn_entry
from opendisk import catalog, image, preview
from opendisk.tsk import VolumeImage
from test_fat import entry


def formatted(path, typ):
    path.touch(exist_ok=False)
    pf = PyFat()
    pf.mkfs(str(path), typ, size=(16 if typ == 16 else 40) << 20)
    pf.close()
    disk = image.inspect(path)
    with path.open("r+b") as f:
        r = catalog.volume_reader(f, disk, None, None)
        f.seek(r.fixed[0] + 32)
        alias = EightDotThree()
        alias.set_str_name("LONGNA~1.TXT")
        f.write(bytes(make_lfn_entry("A very long file name 你好.txt", alias)))
        f.write(entry(bytes(alias), 32, 5, r.cluster + 4))
        for cluster, next_cluster, letter in [
            (5, 9, b"A"),
            (9, 0xFFFF if typ == 16 else 0xFFFFFFF, b"B"),
        ]:
            for table in [r.table, r.table + (r.fixed[0] - r.table) // 2]:
                f.seek(table + cluster * r.width)
                f.write(next_cluster.to_bytes(r.width, "little"))
            f.seek(r.data + (cluster - 2) * r.cluster)
            f.write(letter * r.cluster)
    return image.inspect(path), r.cluster


@pytest.mark.parametrize("typ", [16, 32])
def test_fragmented(tmp_path, typ):
    path = tmp_path / "中文 image.img"
    disk, cluster = formatted(path, typ)
    (row,) = catalog.catalog(disk)["files"]
    assert row["path"] == "/A very long file name 你好.txt"
    result = preview.preview(disk, row["entry_offset"], length=4096)
    assert result["engine"] == "pytsk3"
    assert result["text"] == "A" * cluster + "BBBB"
    with image.open_image(disk) as handle:
        view = VolumeImage(catalog.volume_reader(handle, disk, None, None))
        assert view.read(view.get_size() - 2, 10) == bytes(2)
        with pytest.raises(ValueError):
            view.read(-1, 10)
        with pytest.raises(ValueError):
            view.read(view.get_size() + 1, 10)


def test_gui_backend(tmp_path, monkeypatch):
    wx = pytest.importorskip("wx")
    from opendisk import gui

    disk, _ = formatted(tmp_path / "gui.img", 32)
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
        frame.disks = [disk]
        frame.sources.rebuild()
        frame.select(0)
        frame.browse_files()
        wait(lambda: frame.records is not None)
        frame.records.load_preview()
        wait(lambda: frame.records.pending is None)
        text = frame.records.content.GetValue()
        assert "The Sleuth Kit" in text and text.endswith("BBBB")
    finally:
        frame.Close()
        app.Yield()
