"""Check the real wx controls with synthetic RAW files. No storage inventory."""

from dataclasses import asdict
from hashlib import sha256
import struct
import time

import pytest
from opendisk import image, partition_map as pm
from test_layouts import dual
from test_ntfs import sample

wx = pytest.importorskip("wx")


def fixture(path):
    raw = bytearray(416 * 512)

    def entry(table, slot, kind, start, count):
        raw[table * 512 + 510 : table * 512 + 512] = b"\x55\xaa"
        struct.pack_into(
            "<B3xII", raw, table * 512 + 450 + slot * 16, kind, start, count
        )

    entry(0, 0, 7, 8, 128)
    entry(0, 1, 15, 160, 224)
    entry(160, 0, 7, 13, 128)
    for n in (8, 173):
        raw[n * 512 : (n + 128) * 512] = sample()
    path.write_bytes(raw)
    return pm.open_for_display(path)


def test_mbr_and_ebr(tmp_path):
    d = fixture(tmp_path / "layout.img")
    assert pm.logical(d.parts[1]) and not pm.logical(d.parts[0])
    assert [
        (r.index, r.start // 512, r.end // 512, r.extended) for r in pm.regions(d)
    ] == [
        (None, 1, 8, False),
        (0, 8, 136, False),
        (None, 136, 160, False),
        (None, 161, 173, True),
        (1, 173, 301, False),
        (None, 301, 384, True),
        (None, 384, 416, False),
    ]
    assert all(pm.filesystem(p) == "NTFS?" and not p.volume for p in d.parts)
    assert asdict(d) == asdict(image.inspect(d.path))


@pytest.mark.parametrize("sector", [512, 4096])
def test_gpt_usable(tmp_path, sector):
    p = tmp_path / "disk.raw"
    p.write_bytes(dual(sector))
    disk = pm.open_for_display(p)
    a, b = disk.gpt_usable
    got = pm.regions(disk)
    assert (got[0].start, got[-1].end) == (a, b)
    assert sum(x.length for x in got) == b - a
    assert all(x.index is not None or x.label == "空闲" for x in got)


def test_widths_and_order():
    P = image.Partition
    d = image.Disk(
        "sim",
        1000000,
        "GPT",
        512,
        [
            P("late", 250000, 750000, "Basic"),
            P("small", 0, 1, "System"),
            P("early", 1, 249999, "Basic"),
        ],
    )
    spans = pm.regions(d)
    assert [r.index for r in spans] == [1, 2, 0]
    assert [b - a for r, a, b in pm.geometry(spans, 1013)] == [13, 250, 750]
    for width in (1, 2, 3, 45, 99, 701, 1024):
        boxes = pm.geometry(spans, width)
        assert boxes[0][1] == 0 and boxes[-1][2] == width
        assert all(x[2] == y[1] for x, y in zip(boxes, boxes[1:]))
        assert all(b > a for _, a, b in boxes)
    assert not pm.geometry(spans, 0)
    d.parts[1].size = 2
    assert pm.regions(d)[0].label == "布局范围异常"


def test_unknown_not_free(tmp_path):
    p = tmp_path / "blank.img"
    p.write_bytes(bytes(500))
    assert pm.regions(pm.open_for_display(p)) == [pm.Region(-1, 0, 500)]
    d = image.Disk(
        "metadata", 20480, "物理盘", 512, [image.Partition("D:", 512, 512, "卷范围")]
    )
    assert {r.label for r in pm.regions(d) if r.index is None} == {"未映射"}


@pytest.fixture
def ui(tmp_path):
    from opendisk.gui import Frame

    app = wx.GetApp() or wx.App(False)
    d = fixture(tmp_path / "中文镜像.img")
    original = sha256(d.path.read_bytes()).digest()
    other = tmp_path / "other.img"
    other.write_bytes(bytes(2048))
    frame = Frame(load_devices=False)
    try:
        frame.disks = [d, image.inspect(other)]
        frame.sources.rebuild()
        frame.select(0)
        frame.SetPosition((-32000, -32000))
        frame.Show()
        app.Yield()
        yield frame
    finally:
        frame.Close()
        app.Yield()
        assert original == sha256(d.path.read_bytes()).digest()
        assert other.read_bytes() == bytes(2048)


def mouse(graph, r, event=wx.EVT_LEFT_DOWN):
    rect = next(rect for area, rect in graph.boxes() if area == r)
    e = wx.MouseEvent(event.typeId)
    e.SetPosition(wx.Point(rect.x + rect.width // 2, rect.y + 2))
    e.SetEventObject(graph)
    assert graph.GetEventHandler().ProcessEvent(e)


def click(b):
    e = wx.CommandEvent(wx.EVT_BUTTON.typeId, b.Id)
    e.SetEventObject(b)
    assert b.IsEnabled() and b.GetEventHandler().ProcessEvent(e)


def test_map_selection(ui):
    graph = ui.graph
    areas = pm.regions(ui.disk)
    for r, rect in graph.boxes():
        assert graph.hit(rect.TopLeft) == graph.hit(rect.BottomRight) == r
        assert graph.hit(wx.Point(rect.x, 0)) is None
    mouse(graph, areas[4])
    assert ui.part_index == 1 and ui.lba == 173 and ui.parts.GetFirstSelected() == 1
    assert ui.sources.GetSelection() == ui.sources.items[0, 1]
    assert (
        ui.parts.GetItemTextColour(1)
        == ui.sources.GetItemTextColour(ui.sources.items[0, 1])
        == wx.Colour(pm.color(ui.disk.parts[1]))
    )
    mouse(graph, areas[3])
    assert ui.part_index == -1 and ui.gap == areas[3] and ui.lba == 161
    assert not ui.browse.IsEnabled() and not ui.load_btn.IsEnabled()
    assert ui.parts.GetFirstSelected() == -1
    assert ui.sources.GetSelection() == ui.sources.items[0, -1]
    ui.parts.Select(0)
    wx.Yield()
    assert ui.gap is None and graph.selected(areas[1]) and ui.lba == 8
    ui.sources.SelectItem(ui.sources.items[0, 1])
    wx.Yield()
    assert graph.selected(areas[4]) and not graph.selected(areas[1])
    a, b = graph.arrows
    assert not a.IsEnabled()
    click(b)
    assert ui.index == 1 and not b.IsEnabled() and a.IsEnabled()
    click(a)
    assert ui.index == 0 and ui.gap is None and ui.part_index == -1


def test_scan_scopes_and_context(ui, monkeypatch):
    from opendisk.discovery_dialog import DiscoveryDialog
    from opendisk.deep_dialog import DeepDialog

    seen = []

    def inspect(dlg):
        assert not dlg.pending
        seen.append((int(dlg.start.Value), int(dlg.end.Value)))
        return wx.ID_CANCEL

    for cls in [DiscoveryDialog, DeepDialog]:
        monkeypatch.setattr(cls, "ShowModal", inspect)
    r = pm.regions(ui.disk)[3]
    g = ui.graph
    seen_menu = []

    def popup(menu, where):
        seen_menu.extend(item.GetItemLabelText() for item in menu.GetMenuItems())
        item = menu.FindItem("查找丢失分区…")
        menu.ProcessEvent(wx.CommandEvent(wx.EVT_MENU.typeId, item))

    monkeypatch.setattr(g, "PopupMenu", popup)
    mouse(g, r, wx.EVT_RIGHT_UP)
    assert ui.gap == r and "浏览文件" not in seen_menu and "查找丢失分区…" in seen_menu
    click(ui.lost_btn)
    click(ui.deep_btn)
    mouse(g, r, wx.EVT_LEFT_DCLICK)
    assert seen == [(161 * 512, 173 * 512)] * 4
    actions = dict(g.menu_items(r))
    actions["定位末尾扇区"]()
    assert ui.tabs.Selection == 2 and ui.lba == 172
    part = pm.regions(ui.disk)[1]
    mouse(g, part)
    dict(g.menu_items(part))["文件特征深度扫描…"]()
    click(ui.deep_btn)
    assert seen[-2:] == [(8 * 512, 136 * 512), (0, ui.disk.size)]


def test_reclick_reuses_index(ui):
    g = ui.graph
    r = pm.regions(ui.disk)[4]
    mouse(g, r)
    mouse(g, r, wx.EVT_LEFT_DCLICK)
    end = time.monotonic() + 10
    while ui.search_stop and time.monotonic() < end:
        wx.Yield()
        time.sleep(0.005)
    previous = ui.directory_index
    assert ui.records and previous is not None and ui.tabs.Selection == 1
    mouse(g, r)
    mouse(g, r, wx.EVT_LEFT_DCLICK)
    assert ui.directory_index is previous and ui.search_stop is None
    mouse(g, pm.regions(ui.disk)[3])
    assert ui.directory_index is None and ui.records is None and ui.tabs.Selection == 0


def test_restore_whole_disk(ui):
    r = pm.regions(ui.disk)[3]
    mouse(ui.graph, r)
    tree = ui.sources
    rect = tree.GetBoundingRect(tree.GetSelection(), textOnly=True)
    e = wx.MouseEvent(wx.EVT_LEFT_DOWN.typeId)
    e.SetPosition(wx.Point(rect.x + 4, rect.y + rect.height // 2))
    tree.click_node(e)
    assert ui.gap is None and ui.part_index == -1 and ui.lba == 0


def test_caption_and_colors():
    p = image.Partition(
        "#2", 512, 2048, "Basic", image.Volume(["K:\\"], "NTFS", "中文\r\n资料")
    )
    assert pm.caption(p) == "中文 资料 (K:)"
    assert pm.color(p) == pm.COLORS["NTFS"]
    p.volume.filesystem = "FAT32"
    assert pm.color(p) == pm.COLORS["FAT32"]
    p.kind = "System"
    assert pm.color(p) == pm.COLORS["ESP"]


def test_hover_and_keys(ui):
    r = pm.regions(ui.disk)[4]
    mouse(ui.graph, r, wx.EVT_MOTION)
    assert (
        "173" in ui.graph.GetToolTipText() and "逻辑分区" in ui.graph.GetToolTipText()
    )
    mouse(ui.graph, r)
    for code, start in [(wx.WXK_LEFT, 161), (wx.WXK_RIGHT, 173)]:
        e = wx.KeyEvent(wx.EVT_KEY_DOWN.typeId)
        e.SetKeyCode(code)
        ui.graph.GetEventHandler().ProcessEvent(e)
        assert ui.lba == start
    ui.graph.tip(None)
    assert not ui.graph.GetToolTipText()


@pytest.mark.parametrize(
    "capacity,free",
    [
        (None, 0),
        (10, None),
        (0, 0),
        (-1, 0),
        (9, -1),
        (9, 10),
        (11, 1),
        (True, 0),
        (10, False),
        (10.0, 4),
        (10, "2"),
    ],
)
def test_unknown_volume_space(capacity, free):
    p = image.Partition("P", 0, 10, "Basic")
    assert pm.usage(p) is None
    p.volume = image.Volume(free=free, capacity=capacity)
    assert pm.usage(p) is None


@pytest.mark.parametrize(
    "capacity,free,width,used_pixels,label",
    [
        (1118, 229, 895, 712, "79.5%"),
        (4756, 3628, 428, 102, "23.7%"),
        (100, 100, 31, 0, "0%"),
        (100, 0, 31, 31, "100%"),
        (100, 75, 102, 26, "25%"),
        (2**60, 1, 13, 13, ">99.9%"),
        (2**60, 2**60 - 1, 1, 0, "<0.1%"),
        (2**60, 2**59 + 1, 101, 50, "50%"),
    ],
)
def test_volume_usage_scale(capacity, free, width, used_pixels, label):
    v = image.Volume(free=free, capacity=capacity)
    p = image.Partition("P", 0, capacity * 2, "Basic", v)
    space = pm.usage(p)
    assert space.used == capacity - free
    assert space.percent == label
    assert space.used_width(width) == used_pixels
    assert space.used_width(0) == 0
    assert pm.usage(image.Disk("V", capacity, "逻辑卷", 0, volume=v)) == space


def render_region(graph, region, width):
    height = graph.FromDIP(74)
    bmp = wx.Bitmap(width + 1, height)
    dc = wx.MemoryDC(bmp)
    graph.draw_region(dc, region, wx.Rect(0, 0, width + 1, height))
    dc.SelectObject(wx.NullBitmap)
    return bmp.ConvertToImage()


def test_usage_split_and_unknown(ui):
    g = ui.graph
    r = pm.regions(ui.disk)[1]
    p = ui.disk.parts[0]
    h = g.FromDIP(74)
    y = h - g.FromDIP(8)
    band = g.FromDIP(8)

    def sample(free):
        p.volume = image.Volume(filesystem="NTFS", capacity=32768, free=free)
        return render_region(g, r, 400)

    unverified = render_region(g, r, 400)
    g.tip(r)
    assert "使用率未知" in g.GetToolTipText() and "NTFS?" in g.GetToolTipText()
    full, empty, partial = sample(0), sample(32768), sample(24576)
    dark, light = full.GetGreen(10, y), empty.GetGreen(10, y)
    assert dark < light
    assert unverified.GetRed(10, y) not in (full.GetRed(10, y), empty.GetRed(10, y))
    assert unverified.GetRed(10, y) == sample(32769).GetRed(10, y)
    assert [partial.GetGreen(x, y) for x in (10, 99, 100, 389)] == [
        dark,
        dark,
        light,
        light,
    ]
    for bmp in [unverified, full, empty, partial]:
        assert (
            bmp.GetGreen(10, band) == bmp.GetGreen(389, band) == full.GetGreen(10, band)
        )
    assert full.GetGreen(389, y) == dark and empty.GetGreen(389, y) == light
    p.volume.free = 16384
    for w in (1, 2, 3, 13, 33):
        assert render_region(g, r, w).Width == w + 1


def test_usage_selection_and_details(ui):
    g = ui.graph
    p = ui.disk.parts[0]
    p.volume = image.Volume(filesystem="NTFS", capacity=32768, free=24576)
    ui.select(0)
    r, rect = next((r, b) for r, b in g.boxes() if r.index == 0)
    for x in (rect.x + 8, rect.GetRight() - 8):
        event = wx.MouseEvent(wx.EVT_LEFT_DOWN.typeId)
        event.SetPosition(wx.Point(x, rect.y + rect.height // 2))
        g.GetEventHandler().ProcessEvent(event)
        assert g.selected(r) and ui.part_index == 0 and ui.lba == 8
    g.tip(r)
    tip = g.GetToolTipText()
    assert "卷容量 32.00 KiB" in tip and "8.00 KiB（25%）" in tip
    assert "可用 24.00 KiB" in tip and ui.parts.GetItemText(0, 4) == "24.00 KiB"
    assert "8.00 KiB  (25%)" in [c.Label for c in ui.details.Children]
    bmp = render_region(g, r, 400)
    y = g.FromDIP(74) - g.FromDIP(8)
    assert bmp.GetGreen(99, y) < bmp.GetGreen(100, y)
    assert bmp.GetRed(1, y) == 255
    p.volume.free = 40000
    ui.select(0, 0)
    g.tip(r)
    assert "使用率未知" in g.GetToolTipText() and ui.parts.GetItemText(0, 4) == "—"
    labels = [c.Label for c in ui.details.Children]
    assert (
        labels[labels.index("已用空间") + 1]
        == labels[labels.index("可用空间") + 1]
        == "—"
    )


def test_usage_excludes_gaps_and_keeps_grid(ui):
    g = ui.graph
    gap, logical = pm.regions(ui.disk)[3:5]
    before = render_region(g, gap, 400).GetData()
    ui.disk.volume = image.Volume(free=4, capacity=8)
    ui.disk.parts[1].volume = image.Volume(filesystem="NTFS", free=4, capacity=8)
    assert render_region(g, gap, 400).GetData() == before
    g.tip(gap)
    assert "已用" not in g.GetToolTipText() and "使用率" not in g.GetToolTipText()
    g.tip(logical)
    assert "逻辑分区" in g.GetToolTipText() and "50%" in g.GetToolTipText()
    stride = g.FromDIP(6)
    bmp = render_region(g, logical, 400)
    y = g.FromDIP(17) + stride * 5 + 1
    for x in (stride * 2, 400 // stride * stride - stride * 2):
        assert bmp.GetRed(x, y) == 0x60 and bmp.GetRed(x + 1, y) != 0x60
