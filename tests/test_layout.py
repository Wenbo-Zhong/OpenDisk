import pytest

wx = pytest.importorskip("wx")


def test_selection_and_tabs(tmp_path, monkeypatch):
    from opendisk import gui, image, layout

    app = wx.GetApp() or wx.App(False)
    monkeypatch.setattr(gui.Frame, "reload", lambda self: None)
    frame = gui.Frame()
    try:
        path = tmp_path / "layout.img"
        path.write_bytes(bytes(100 * 512))
        d = image.inspect(path)
        d.parts = [
            image.Partition("EFI", 512, 512, "System"),
            image.Partition("Data", 2048, 96 * 512, "Basic"),
        ]
        frame.disks = [d]
        frame.sources.rebuild()
        frame.select(0)
        frame.sources.SelectItem(frame.sources.items[0, 1])
        app.Yield()
        assert frame.parts.GetFirstSelected() == 1 and frame.lba == 4
        frame.parts.Select(0)
        app.Yield()
        assert frame.sources.GetSelection() == frame.sources.items[0, 0]
        assert frame.lba == 1
        segments = layout.ranges(d, 800)
        assert segments[0][2] - segments[0][1] >= 13
        assert segments[-1][2] == 800
        frame.sector_tab()
        assert frame.tabs.GetSelection() == 2 and frame.entry.GetValue() == "1"
        frame.tabs.SetSelection(0)
        assert frame.part_index == 0
    finally:
        frame.Close()
        app.Yield()
