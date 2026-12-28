"""Native desktop controls and drawing helpers for the storage workspace."""

import wx
import wx.svg
from .partition_map import (
    caption,
    filesystem,
    kind,
    color,
    logical,
    regions,
    geometry,
    usage,
)


def draw_usage(dc, body, space):
    """The two shades are one volume, with a common highlight and label."""
    x, y, w, h = body
    if space is None:
        dc.GradientFillLinear(body, "#93afd2", "#b9dff4", wx.SOUTH)
        return
    split = space.used_width(w)
    shine = h // 9
    base = h // 4
    for left, width, blue, light, cyan in (
        (x, split, "#4080ff", "#8faff3", "#3ed6ff"),
        (x + split, w - split, "#59a6ff", "#bdd6f9", "#52fbff"),
    ):
        if not width:
            continue
        for start, end, first, last in (
            (0, shine, blue, light),
            (shine, base, light, blue),
            (base, h, blue, cyan),
        ):
            if end > start:
                dc.GradientFillLinear(
                    wx.Rect(left, y + start, width, end - start), first, last, wx.SOUTH
                )


# Small original vector glyphs for toolbar and tree, in a 32-unit viewport.
DRIVE = '<path fill="#ccd6df" stroke="#455969" d="M3 20L8 6H24L29 20V26H3Z"/><rect x="3" y="19" width="26" height="8" rx="2" fill="#4a596c"/><path stroke="#a3ef81" stroke-width="2" d="M20 23H25"/>'
LENS = '<path stroke="#774019" stroke-width="5" d="M19 19L29 29"/><circle cx="13" cy="13" r="10" fill="#dbf6ff" stroke="#a75816" stroke-width="2.5"/><path stroke="#fff" stroke-width="3" d="M6 14Q6 7 14 6"/>'
ICONS = {
    "disk": DRIVE,
    "open": '<path fill="#e5a128" stroke="#956122" d="M2 7H12L15 10H27V26H2Z"/><rect x="8" y="5" width="17" height="18" fill="#ecf7ff" stroke="#5680ab"/><path fill="#ffcf51" stroke="#a27222" d="M2 26L6 14H31L27 26Z"/>',
    "refresh": '<path fill="#1778bf" d="M5 18A11 11 0 0 1 23 7L27 3V14H16L20 10A7 7 0 0 0 9 18Z"/><path fill="#2e9f60" d="M27 14A11 11 0 0 1 9 25L5 29V18H16L12 22A7 7 0 0 0 23 14Z"/>',
    "health": DRIVE
    + '<path fill="#e44342" stroke="#a62424" d="M16 20L7 11C2 4 11 0 16 6C21 0 30 4 25 11Z"/><path stroke="white" fill="none" stroke-width="1.6" d="M8 11H13L15 8L17 14L19 11H24"/>',
    "check": DRIVE
    + '<path stroke="#238339" fill="none" stroke-width="4" d="M8 11L14 16L26 3"/>',
    "files": '<path fill="#efb22e" stroke="#926629" d="M2 7H12L16 11H29V26H2Z"/><path fill="#ffd961" stroke="#a77114" d="M2 14H29V26H2Z"/><circle cx="22" cy="16" r="7" stroke="#286796" stroke-width="2.5" fill="#e3f7ff"/><path d="M27 21L31 26" stroke="#235580" stroke-width="3"/>',
    "find": LENS,
    "export": DRIVE
    + '<path fill="#2d9e57" stroke="#127743" d="M13 17V10H8L16 1L24 10H19V17Z"/>',
    "sector": '<rect x="3" y="3" width="26" height="26" rx="2" fill="#deeffd" stroke="#2364a0"/><path stroke="#397fc4" stroke-width="2" d="M4 10H28M4 17H28M4 23H28M11 4V28M20 4V28"/><path fill="#f18420" d="M12 11H19V16H12Z"/>',
    "volume": '<path fill="#63bdf1" stroke="#17659b" d="M2 9H30V24H2Z"/><path fill="#1274b9" d="M3 10H13V23H3Z"/><path stroke="white" d="M4 13H28"/>',
}


def icon(key, n):
    svg = f'<svg xmlns="http://www.w3.org/2000/svg" width="32" height="32">{ICONS[key]}</svg>'
    return wx.svg.SVGimage.CreateFromBytes(svg.encode()).ConvertToBitmap(
        scale=n / 32, width=n, height=n
    )


def size(n):
    if n is None:
        return "—"
    for unit in ("B", "KiB", "MiB", "GiB", "TiB", "PiB"):
        if n < 1024 or unit == "PiB":
            return f"{n:.2f} {unit}"
        n /= 1024


def device_name(d):
    if d.number is not None:
        return f"HD{d.number}: {d.name}"
    if d.path:
        return d.name
    return f"逻辑卷 {d.name}"


class DeviceTree(wx.TreeCtrl):
    def __init__(self, parent, frame):
        super().__init__(
            parent,
            style=wx.TR_HIDE_ROOT
            | wx.TR_HAS_BUTTONS
            | wx.TR_LINES_AT_ROOT
            | wx.TR_SINGLE
            | wx.BORDER_SUNKEN,
        )
        self.SetBackgroundColour("#fffff0")
        self.SetIndent(16)
        self.frame = frame
        self.items = {}
        self.updating = False
        images = wx.ImageList(16, 16)
        for key in ("disk", "volume", "open"):
            images.Add(icon(key, 16))
        self.AssignImageList(images)
        self.Bind(wx.EVT_TREE_SEL_CHANGED, self.changed)
        self.Bind(wx.EVT_LEFT_DOWN, self.click_node)

    def click_node(self, event):
        # A gap already points at the disk node. Clicking that same node
        # doesn't generate TREE_SEL_CHANGED, but should restore disk scope.
        if self.frame.gap:
            item, flags = self.HitTest(event.GetPosition())
            if item == self.GetSelection() and flags & wx.TREE_HITTEST_ONITEM:
                self.frame.focus_part(-1)
        event.Skip()

    def rebuild(self):
        self.updating = True
        try:
            self.DeleteAllItems()
            self.items.clear()
            root = self.AddRoot("OpenDisk")
            for i, d in enumerate(self.frame.disks):
                node = self.AppendItem(
                    root, f"{device_name(d)} ({size(d.size)})", 2 if d.path else 0
                )
                self.SetItemBold(node)
                self.SetItemData(node, (i, -1))
                self.items[i, -1] = node
                for j, p in enumerate(d.parts):
                    fs = filesystem(p)
                    child = self.AppendItem(
                        node, f"{caption(p)}  {fs}  ({size(p.size)})", 1
                    )
                    self.SetItemData(child, (i, j))
                    self.SetItemTextColour(child, color(p))
                    self.items[i, j] = child
                self.Expand(node)
        finally:
            self.updating = False

    def mark(self, i, j):
        item = self.items.get((i, j))
        if item and self.GetSelection() != item:
            self.updating = True
            try:
                self.SelectItem(item)
                self.EnsureVisible(item)
            finally:
                self.updating = False

    def changed(self, event):
        if self.frame.closed or not self or self.updating or not event.GetItem().IsOk():
            return
        data = self.GetItemData(event.GetItem())
        if data is None:
            return
        i, j = data
        if i != self.frame.index:
            self.frame.select(i, j)
        else:
            self.frame.focus_part(j)


def ranges(d, width):
    """Partition-only projection retained for callers of the original helper."""
    return [
        (r.index, a, b)
        for r, a, b in geometry(regions(d), width)
        if r.index is not None
    ]


class Map(wx.Panel):
    def __init__(self, parent, frame):
        super().__init__(parent, style=wx.WANTS_CHARS)
        self.frame = frame
        self.SetMinSize((-1, self.FromDIP(84)))
        self.SetBackgroundStyle(wx.BG_STYLE_PAINT)
        self.Bind(wx.EVT_PAINT, self.paint)
        self.Bind(wx.EVT_SIZE, lambda e: (self.Refresh(), e.Skip()))
        self.Bind(wx.EVT_LEFT_DOWN, self.pick)
        self.Bind(wx.EVT_LEFT_DCLICK, self.activate)
        self.Bind(wx.EVT_RIGHT_UP, self.context)
        self.Bind(wx.EVT_MOTION, self.hover)
        self.Bind(wx.EVT_LEAVE_WINDOW, lambda e: self.tip(None))
        self.Bind(wx.EVT_KEY_DOWN, self.key)
        self.cache = None
        self.hot = None
        self.arrows = []
        for step, label, glyph, shade in [
            (-1, "上一块磁盘", "◀", "#196bb5"),
            (1, "下一块磁盘", "▶", "#ad5604"),
        ]:
            button = wx.Button(self, label=glyph, style=wx.BORDER_NONE | wx.BU_EXACTFIT)
            button.SetSize(
                self.FromDIP(10 if step < 0 else 35),
                self.FromDIP(4),
                self.FromDIP(25),
                self.FromDIP(24),
            )
            button.SetForegroundColour(shade)
            button.SetName(label)
            button.Bind(wx.EVT_BUTTON, lambda e, delta=step: self.switch(delta))
            self.arrows.append(button)

    def sync(self):
        f = self.frame
        self.tip(None)
        self.cache = None
        for n, button in enumerate(self.arrows):
            target = f.index + (-1 if n == 0 else 1)
            valid = bool(f.disk and 0 <= target < len(f.disks))
            button.Enable(valid)
            button.SetToolTip(
                button.GetName()
                + ("   " + device_name(f.disks[target]) if valid else "")
            )
        self.Refresh()

    def switch(self, delta):
        f = self.frame
        target = f.index + delta
        if f.disk and 0 <= target < len(f.disks):
            f.select(target)

    def boxes(self):
        w, h = self.GetClientSize()
        x = self.FromDIP(71)
        pad = self.FromDIP(5)
        if not self.frame.disk or w <= x + pad or h <= 2 * pad:
            return []
        key = (id(self.frame.disk), w, h, x, pad)
        if self.cache is None or self.cache[0] != key:
            spans = geometry(regions(self.frame.disk), w - x - pad, self.FromDIP(13))
            self.cache = (
                key,
                [(r, wx.Rect(x + a, pad, b - a, h - 2 * pad)) for r, a, b in spans],
            )
        return self.cache[1]

    def hit(self, pos):
        return next((r for r, rect in self.boxes() if rect.Contains(pos)), None)

    def selected(self, r):
        return (
            self.frame.gap == r
            if r.index is None
            else (self.frame.gap is None and self.frame.part_index == r.index)
        )

    def lines(self, r):
        d = self.frame.disk
        if r.label:
            return [r.label, "扩展分区内" if r.extended else "", size(r.length)]
        p = d.parts[r.index] if r.index >= 0 else d
        return [caption(p), filesystem(p) or kind(p), size(r.length)]

    def tip(self, r):
        if self.hot == r:
            return
        self.hot = r
        if r is None:
            self.UnsetToolTip()
            self.SetCursor(wx.NullCursor)
            return
        self.SetCursor(wx.Cursor(wx.CURSOR_HAND))
        d = self.frame.disk
        lines = [
            "  ·  ".join(x for x in self.lines(r) if x),
            f"字节 {r.start:,} – {r.end - 1:,}   共 {r.length:,} B",
        ]
        if d.sector:
            lines.append(f"LBA {r.start // d.sector:,} – {(r.end - 1) // d.sector:,}")
        if r.index is None:
            lines.append(
                "分区表外的间隙不代表数据可恢复。"
                if r.label == "空闲"
                else "缺少完整映射，空间状态未知。"
            )
        else:
            p = d.parts[r.index] if r.index >= 0 else d
            if logical(p):
                lines.append("逻辑分区")
            if filesystem(p).endswith("?"):
                lines.append("仅有卷头线索，文件系统尚未完整验证。")
            space = usage(p) if not r.label else None
            if space:
                lines.append(
                    f"卷容量 {size(space.capacity)}   已用 {size(space.used)}（{space.percent}）"
                    f"   可用 {size(space.free)}"
                )
            else:
                lines.append("卷空间使用率未知")
        self.SetToolTip("\n".join(lines))

    def hover(self, event):
        self.tip(self.hit(event.GetPosition()))

    def choose(self, r):
        f = self.frame
        if self.selected(r) and not f.candidate:
            return
        if r.index is None:
            f.focus_part(-1, gap=r)
        else:
            f.focus_part(r.index)

    def pick(self, event):
        self.SetFocus()
        r = self.hit(event.GetPosition())
        if r:
            self.choose(r)
        elif (
            self.frame.disk
            and event.GetX() < self.FromDIP(71)
            and (self.frame.gap or self.frame.part_index >= 0 or self.frame.candidate)
        ):
            self.frame.focus_part(-1)

    def activate(self, event):
        r = self.hit(event.GetPosition())
        if r:
            self.open_region(r)

    def open_region(self, r):
        self.choose(r)
        f = self.frame
        if not f.disk.path:
            f.tabs.ChangeSelection(0)
            f.SetStatusText("文件、扇区和扫描操作仅支持普通镜像")
        elif r.index is None:
            f.find_volumes()
        elif not r.label and (
            f.tabs.GetSelection() != 1 or (not f.records and not f.search_stop)
        ):
            f.browse_files()

    def menu_items(self, r):
        f = self.frame
        actions = [
            (
                "查看分区参数" if r.index is not None else "查看区域范围",
                lambda: f.tabs.ChangeSelection(0),
            )
        ]
        def local_action(name, label):
            if f.can_disk_action(name, r):
                actions.append((label, lambda disk=f.disk: f.disk_action(name, r) if f.disk is disk else None))

        local_action("recovery", "写入中断诊断与恢复…")
        if f.disk.path and r.label != "布局范围异常":
            local_action("init", "初始化镜像为 GPT…")
            if f.can_edit_gpt() and r.index != -1:
                label = "新建分区…" if r.index is None else "删除分区（加入待执行）…"
                actions.append((label, lambda disk=f.disk: f.edit_gpt(r) if f.disk is disk else None))
                local_action("format", "FAT32 快速格式化…")
                local_action("batch", "统一备份核验与批量撤销…")
                local_action("undo", "撤销已保存的 GPT 编辑…")
            if r.index is not None:
                actions.append(("浏览文件", f.browse_files))
            actions.extend(
                [
                    ("定位起始扇区", lambda: f.show_region_sector(r.start)),
                    ("定位末尾扇区", lambda: f.show_region_sector(r.end - 1)),
                    ("查找丢失分区…", lambda: f.find_volumes(r)),
                    ("文件特征深度扫描…", lambda: f.deep_scan(r)),
                ]
            )
        return actions

    def context(self, event):
        r = self.hit(event.GetPosition())
        if r is None:
            return
        self.choose(r)
        menu = wx.Menu()
        try:
            for label, action in self.menu_items(r):
                item = menu.Append(wx.ID_ANY, label)
                menu.Bind(wx.EVT_MENU, lambda e, fn=action: fn(), item)
            self.PopupMenu(menu, event.GetPosition())
        finally:
            menu.Destroy()

    def key(self, event):
        key = event.GetKeyCode()
        targets = [r for r, _ in self.boxes()]
        current = next((i for i, r in enumerate(targets) if self.selected(r)), None)
        if targets and key in (wx.WXK_LEFT, wx.WXK_RIGHT):
            step = -1 if key == wx.WXK_LEFT else 1
            i = (
                (0 if step == 1 else len(targets) - 1)
                if current is None
                else current + step
            )
            if 0 <= i < len(targets):
                self.choose(targets[i])
        elif current is not None and key == wx.WXK_RETURN:
            self.open_region(targets[current])
        else:
            event.Skip()

    def paint(self, event):
        dc = wx.AutoBufferedPaintDC(self)
        dc.SetBackground(wx.Brush(self.GetParent().GetBackgroundColour()))
        dc.Clear()
        d = self.frame.disk
        w, h = self.GetClientSize()
        if not d or h < self.FromDIP(40):
            return
        dc.SetTextForeground("#17283c")
        label = "镜像" if d.path else "基本" if d.number is not None else "本地"
        dc.DrawLabel(
            label + "\n" + d.style,
            wx.Rect(0, self.FromDIP(28), self.FromDIP(70), h - self.FromDIP(31)),
            wx.ALIGN_CENTER,
        )
        dc.SetFont(self.GetFont().Bold())
        for region, rect in self.boxes():
            self.draw_region(dc, region, rect)

    def draw_region(self, dc, r, rect):
        x, y, w, h = rect
        w = max(1, w - 1)
        band = self.FromDIP(17)
        gap = r.index is None
        p = self.frame.disk if gap or r.index == -1 else self.frame.disk.parts[r.index]
        ink = color(p)
        body = wx.Rect(x, y + band, w, h - band)
        if gap:
            ink, top, bottom = (
                ("#328458", "#94d7ac", "#def3de")
                if r.extended
                else ("#848b94", "#c8cfd7", "#f1f3f6")
            )
        dc.GradientFillLinear(
            wx.Rect(x, y, w, band), wx.Colour(ink).ChangeLightness(125), ink, wx.SOUTH
        )
        if gap:
            dc.GradientFillLinear(body, top, bottom, wx.SOUTH)
        else:
            draw_usage(dc, body, usage(p) if not r.label else None)
        dc.SetBrush(wx.TRANSPARENT_BRUSH)
        dc.SetPen(wx.Pen(ink))
        dc.DrawRectangle(x, y, w, h)
        if not gap and logical(p):
            dc.SetPen(wx.Pen("#60b4e0"))
            stride = self.FromDIP(6)
            for xx in range(x + stride, x + w - 1, stride):
                dc.DrawLine(xx, y + band, xx, y + h - 1)
            for yy in range(y + band + stride, y + h - 1, stride):
                dc.DrawLine(x + 1, yy, x + w - 1, yy)
        if self.selected(r) and w >= 3:
            border = min(self.FromDIP(3), max(1, w // 3))
            dc.SetPen(wx.Pen("#ff1971", border))
            dc.DrawRectangle(
                x + border // 2,
                y + band + border // 2,
                w - border + 1,
                h - band - border + 1,
            )
        if w < self.FromDIP(34):
            return
        name, fs, capacity = self.lines(r)
        avail = w - self.FromDIP(8)
        if dc.GetTextExtent(name)[0] > avail:
            name = wx.Control.Ellipsize(name, dc, wx.ELLIPSIZE_MIDDLE, avail)
        lines = [
            s for s in (name, fs, capacity) if s and dc.GetTextExtent(s)[0] <= avail
        ]
        if lines:
            dc.DrawLabel("\n".join(lines), body, wx.ALIGN_CENTER)
