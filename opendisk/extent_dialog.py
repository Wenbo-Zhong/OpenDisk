"""Inspect paged file ranges without giving untrusted names any path semantics."""

from threading import Event

import wx

from .extents import file_extents
from .jobs import resources

LAYOUT = {
    "resident": "MFT 驻留",
    "empty": "空文件",
    "contiguous": "连续",
    "fragmented": "碎片",
    "unknown": "分布未知",
}
KINDS = {
    "data": "数据",
    "resident": "驻留内容",
    "fixup": "更新序列",
    "logical_zero": "逻辑零",
    "unknown": "未知",
}
STATES = {
    "allocated": "已分配",
    "free": "空闲",
    "mixed": "部分占用",
    "resident": "驻留",
    "unknown": "未知",
    "not_applicable": "不适用",
    "conflict": "冲突",
    "partial": "仅首簇",
    "empty": "空文件",
}


class VolumeStrip(wx.Panel):
    """The whole volume is the scale. Only show verified targets on the current page."""

    def __init__(self, parent):
        super().__init__(parent, size=(-1, 54))
        self.SetBackgroundStyle(wx.BG_STYLE_PAINT)
        self.Bind(wx.EVT_PAINT, self.paint)
        self.Bind(wx.EVT_SIZE, lambda e: self.Refresh())
        self.Bind(wx.EVT_LEFT_DOWN, self.choose)
        self.SetToolTip(
            "按卷内位置绘制本页可跳转的字节段，蓝色为当前选择。小段至少显示 3 像素，重叠时请用下表选择。"
        )

    def spans(self):
        info = self.Parent.result
        if not info:
            return
        width = max(3, self.GetClientSize().width)
        for i, seg in enumerate(info["extents"]):
            if not seg["can_jump"]:
                continue
            start = seg["image_offset"] - info["volume_offset"]
            left = min(width - 3, start * width // info["volume_size"])
            right = max(
                left + 3, (start + seg["length"]) * width // info["volume_size"]
            )
            yield i, left, right

    def paint(self, event):
        dc = wx.AutoBufferedPaintDC(self)
        dc.SetBackground(wx.Brush(self.Parent.GetBackgroundColour()))
        dc.Clear()
        info = self.Parent.result
        if not info:
            return
        w = self.GetClientSize().width
        dc.SetPen(wx.TRANSPARENT_PEN)
        dc.SetBrush(wx.Brush("#D9DEE5"))
        dc.DrawRectangle(0, 5, w, 14)
        selected = self.Parent.listing.GetFirstSelected()
        for i, x, end in sorted(self.spans(), key=lambda item: item[0] == selected):
            dc.SetBrush(wx.Brush("#165BAA" if i == selected else "#38A198"))
            dc.DrawRectangle(x, 5, end - x, 14)
        base = info["volume_offset"]
        label = f"卷起点 {base:,} B"
        tail = f"卷末字节 {base + info['volume_size'] - 1:,} B"
        center = f"本页位置   ·   全文件可定位 {info['jumpable_bytes']:,} B   ·   逻辑零 {info['logical_zero_bytes']:,} B"
        dc.SetFont(self.GetFont())
        dc.SetTextForeground(self.Parent.GetForegroundColour())
        dc.DrawText(label, 0, 23)
        left, right = dc.GetTextExtent(label)[0], w - dc.GetTextExtent(tail)[0]
        dc.DrawText(tail, right, 23)
        gap = right - left - dc.GetTextExtent(center)[0]
        if gap > 12:
            dc.DrawText(center, left + gap // 2, 23)

    def choose(self, event):
        if self.Parent.pending or not 5 <= event.GetY() < 19:
            return
        for i, x, end in self.spans():
            if x <= event.GetX() < end:
                self.Parent.listing.Select(i)
                self.Parent.listing.EnsureVisible(i)
                break


class ExtentDialog(wx.Dialog):
    PAGE = 25

    def __init__(self, panel, entry, stream_id, start):
        super().__init__(
            panel,
            title="文件分布与扇区定位",
            size=(930, 560),
            style=wx.DEFAULT_DIALOG_STYLE | wx.RESIZE_BORDER,
        )
        self.SetMinSize((800, 410))
        self.frame = panel.frame
        self.disk, self.part, self.entry = panel.disk, panel.part, entry
        self.scan = self.frame.directory_index
        self.stream_id = stream_id
        self.pending = self.target = self.result = None
        self.history = []
        self.skip = 0
        outer = wx.BoxSizer(wx.VERTICAL)
        layout = wx.BoxSizer(wx.VERTICAL)
        outer.Add(layout, 1, wx.EXPAND | wx.ALL, 12)
        self.SetSizer(outer)
        self.title = wx.StaticText(
            self, style=wx.ST_ELLIPSIZE_END | wx.ST_NO_AUTORESIZE
        )
        self.title.SetFont(self.GetFont().Bold())
        self.title.SetMinSize((-1, 24))
        layout.Add(self.title, 0, wx.EXPAND)
        self.summary = wx.StaticText(
            self, style=wx.ST_ELLIPSIZE_END | wx.ST_NO_AUTORESIZE
        )
        self.summary.SetMinSize((-1, 22))
        layout.Add(self.summary, 0, wx.EXPAND)
        self.strip = VolumeStrip(self)
        layout.Add(self.strip, 0, wx.EXPAND)
        nav = wx.BoxSizer(wx.HORIZONTAL)
        nav.Add(
            wx.StaticText(self, label="文件内偏移 (B)"),
            0,
            wx.ALIGN_CENTER_VERTICAL | wx.RIGHT,
            8,
        )
        self.offset = wx.TextCtrl(
            self, value=str(start), style=wx.TE_PROCESS_ENTER, size=(150, -1)
        )
        nav.Add(self.offset, 0, wx.RIGHT, 5)
        self.offset.Bind(wx.EVT_TEXT_ENTER, self.locate)
        self.offset.Bind(wx.EVT_TEXT, self.edited)

        def button(bar, label, handler):
            item = wx.Button(self, label=label)
            item.Bind(wx.EVT_BUTTON, handler)
            bar.Add(item, 0, wx.LEFT, 5)
            return item

        self.find = button(nav, "定位字节", self.locate)
        nav.AddStretchSpacer()
        self.previous = button(nav, "上一页", self.back)
        self.forward = button(nav, "下一页", self.more)
        layout.Add(nav, 0, wx.EXPAND | wx.BOTTOM, 8)
        self.listing = wx.ListCtrl(
            self, style=wx.LC_REPORT | wx.LC_SINGLE_SEL | wx.LC_HRULES
        )
        for i, (label, width) in enumerate(
            [
                ("段", 49),
                ("文件起点 (B)", 134),
                ("长度 (B)", 104),
                ("类型", 96),
                ("镜像起点 (B)", 150),
                ("起始 LBA", 116),
                ("扇区内 (B)", 92),
                ("簇分配", 95),
            ]
        ):
            self.listing.InsertColumn(i, label, width=width)
        layout.Add(self.listing, 1, wx.EXPAND)
        self.listing.Bind(wx.EVT_LIST_ITEM_SELECTED, lambda e: self.selection())
        self.listing.Bind(wx.EVT_LIST_ITEM_ACTIVATED, self.jump)
        self.message = wx.StaticText(
            self, style=wx.ST_ELLIPSIZE_END | wx.ST_NO_AUTORESIZE
        )
        self.message.SetMinSize((-1, 24))
        layout.Add(self.message, 0, wx.EXPAND | wx.TOP, 8)
        self.warning = wx.StaticText(
            self,
            label="仅显示镜像中的记录和分配证据。空闲不代表原内容仍在。逻辑零和未知区间不提供数据地址。",
        )
        layout.Add(self.warning, 0, wx.BOTTOM, 10)
        buttons = wx.BoxSizer(wx.HORIZONTAL)
        buttons.AddStretchSpacer()
        self.go = button(buttons, "跳到数据扇区", self.jump)
        buttons.Add(wx.Button(self, wx.ID_CANCEL, "关闭"), 0, wx.LEFT, 8)
        layout.Add(buttons, 0, wx.EXPAND)
        self.Bind(wx.EVT_WINDOW_DESTROY, self.destroyed)
        self.Layout()
        self.CentreOnParent()
        self.request(file_offset=start)

    def destroyed(self, event):
        if event.GetEventObject() is self and self.pending:
            self.pending.set()
        event.Skip()

    def edited(self, event):
        self.go.Disable()
        self.message.SetLabelText("按回车定位输入的字节，或选择数据段。")

    def locate(self, event=None):
        try:
            pos = int(self.offset.GetValue())
            if pos < 0:
                raise ValueError
        except ValueError:
            self.message.SetLabelText("文件偏移必须为非负十进制整数。")
            return
        self.request(file_offset=pos)

    def more(self, event=None):
        self.request(skip=self.result["next_skip"], history=[*self.history, self.skip])

    def back(self, event=None):
        self.request(skip=self.history[-1], history=self.history[:-1])

    def request(self, *, skip=0, file_offset=None, history=None, jump_to=None):
        if self.pending:
            return
        stop = self.pending = Event()
        for control in (
            self.listing,
            self.previous,
            self.forward,
            self.offset,
            self.find,
            self.go,
        ):
            control.Disable()
        self.message.SetLabelText("正在复核记录、数据段和分配状态…")

        def work():
            return file_extents(
                self.disk,
                self.entry,
                self.part,
                stream_id=self.stream_id,
                file_offset=file_offset,
                skip=skip,
                limit=self.PAGE,
                scan=self.scan,
                cancel=stop,
            )

        def finish(task):
            if stop.is_set() or not self or self.pending is not stop:
                return
            self.pending = None
            self.offset.Enable()
            self.find.Enable()
            self.listing.Enable()
            try:
                result = task.result()
                if jump_to is not None:
                    loc = result["location"]
                    if not loc or not loc["can_jump"] or loc["image_offset"] != jump_to:
                        raise ValueError("映射已变化或无法验证，请重新定位。")
                    self.target = loc
                    self.EndModal(wx.ID_OK)
                    return
            except Exception as exc:
                self.result = None
                self.strip.Refresh()
                self.listing.DeleteAllItems()
                self.summary.SetLabelText("")
                self.title.SetLabelText("无法定位文件数据")
                self.message.SetLabelText(str(exc))
                return
            self.history = history or []
            self.render(result)

        task = self.frame.pool.submit(work, resources(self.disk, self.frame.disks))
        task.add_done_callback(
            lambda future: None if stop.is_set() else wx.CallAfter(finish, future)
        )

    def render(self, r):
        self.result = r
        self.strip.Refresh()
        rows = r["extents"]
        self.skip = rows[0]["index"] if rows else 0
        if self.skip and not self.history:
            self.history = list(range(self.skip % self.PAGE, self.skip, self.PAGE))
            if not self.history or self.history[0] != 0:
                self.history.insert(0, 0)
        self.previous.Enable(bool(self.history))
        self.forward.Enable(r["next_skip"] is not None)
        a = r["allocation"]
        name = r["name"] + (
            f"   ·   流 #{self.stream_id} {r['stream_name']}" if self.stream_id else ""
        )
        self.title.SetLabelText(("已删除   " if r["deleted"] else "") + name)
        runs = "未知" if r["physical_runs"] is None else str(r["physical_runs"])
        self.summary.SetLabelText(
            f"{r['filesystem']}   {r['size']:,} B   {LAYOUT[r['layout']]}   外部连续段 {runs}   "
            f"分配 {STATES[a['status']]}   已查 {a['checked_clusters']:,} / {a['total_clusters']:,} 簇   "
            f"扇区 {r['sector_size']} B   共 {r['matched']} 行"
        )
        self.warning.SetLabelText(a["reason"] + "。" + r["note"])
        self.warning.Wrap(max(720, self.GetClientSize().width - 40))
        self.listing.DeleteAllItems()
        for i, e in enumerate(rows):
            self.listing.InsertItem(i, str(e["index"] + 1))
            for col, value in enumerate(
                (
                    e["file_offset"],
                    e["length"],
                    KINDS[e["kind"]],
                    e["image_offset"],
                    e["lba"],
                    e["within_sector"],
                    STATES[e["allocation"]],
                ),
                1,
            ):
                self.listing.SetItem(i, col, "—" if value is None else str(value))
        if rows:
            self.listing.Select(0)
            self.selection()
        else:
            self.message.SetLabelText("空文件没有可跳转的数据。")
        self.Layout()

    def selection(self):
        self.strip.Refresh()
        i = self.listing.GetFirstSelected()
        self.go.Disable()
        if i < 0 or self.pending or not self.result:
            return
        e = self.result["extents"][i]
        loc = self.result["location"]
        self.selected = loc if loc and loc["index"] == e["index"] else e
        s = self.selected
        self.offset.ChangeValue(str(s["file_offset"]))
        if s["can_jump"]:
            self.go.Enable()
            text = f"文件偏移 {s['file_offset']} B   →   镜像偏移 {s['image_offset']} B   ·   LBA {s['lba']} + {s['within_sector']} B"
        elif e["kind"] == "logical_zero":
            text = "此区间按逻辑零读取，不定位未初始化的原始字节。"
        else:
            text = "映射未知或分配校验未通过，不提供数据跳转。"
        self.message.SetLabelText(text)

    def jump(self, event=None):
        if self.go.IsEnabled():
            self.request(
                file_offset=self.selected["file_offset"],
                jump_to=self.selected["image_offset"],
            )
