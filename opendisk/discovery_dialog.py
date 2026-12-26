"""Read-only lost-volume search. Neither the source tree nor the partition table changes."""

from concurrent.futures import CancelledError
from threading import Event

import wx

from . import discovery
from .jobs import resources

STATES = {
    "unconfirmed": "未确认",
    "truncated": "引导扇区截断",
    "outside_image": "超出镜像",
    "outside_range": "超出范围",
    "invalid_structure": "结构异常",
    "existing": "已有分区",
    "backup": "备份引导区",
    "conflict": "重叠冲突",
    "browsable": "可尝试浏览",
    "probe_budget": "探测预算不足",
}


def flag(value):
    return {True: "通过", False: "不通过", None: "未核实"}[value]


class DiscoveryDialog(wx.Dialog):
    def __init__(self, frame, *, parent=None):
        super().__init__(
            parent or frame,
            title="查找丢失分区 · 只读候选卷",
            style=wx.DEFAULT_DIALOG_STYLE | wx.RESIZE_BORDER,
        )
        self.frame = frame
        self.disk = frame.disk
        self.pending = self.batch = self.selected = None
        self.closing = False
        box = wx.BoxSizer(wx.VERTICAL)
        box.Add(
            wx.StaticText(
                self,
                label=f"搜索按 {self.disk.sector} B 扇区对齐，含起点、不含终点。每批最多 64 MiB、100 项。引导和根目录探测也占用预算。",
            ),
            0,
            wx.ALL,
            12,
        )
        line = wx.BoxSizer(wx.HORIZONTAL)

        def field(label, value):
            line.Add(
                wx.StaticText(self, label=label),
                0,
                wx.ALIGN_CENTER_VERTICAL | wx.RIGHT,
                5,
            )
            item = wx.TextCtrl(self, value=str(value), size=(132, -1))
            item.SetMaxLength(20)
            item.Bind(wx.EVT_TEXT, self.changed)
            line.Add(item, 1, wx.RIGHT, 12)
            return item

        self.start = field("起点 (B)", 0)
        self.end = field("终点 (B)", self.disk.size)
        self.budget = field("读取预算 (B)", discovery.MAX_BYTES)
        self.find = wx.Button(self, label="开始查找")
        self.find.Bind(wx.EVT_BUTTON, self.run)
        self.stop = wx.Button(self, label="取消查找")
        self.stop.Bind(wx.EVT_BUTTON, self.cancel)
        self.stop.Disable()
        line.Add(self.find, 0, wx.RIGHT, 6)
        line.Add(self.stop)
        box.Add(line, 0, wx.EXPAND | wx.LEFT | wx.RIGHT, 12)
        self.bar = wx.Gauge(self, range=1000)
        box.Add(self.bar, 0, wx.EXPAND | wx.ALL, 12)
        self.status = wx.StaticText(
            self, label="请核对范围后开始。仅扫描原始镜像，不执行修复。"
        )
        box.Add(self.status, 0, wx.LEFT | wx.RIGHT, 12)
        self.listing = wx.ListCtrl(
            self, style=wx.LC_REPORT | wx.LC_SINGLE_SEL, size=(885, 228)
        )
        for i, (name, width) in enumerate(
            [
                ("起点 (B)", 118),
                ("长度 (B)", 126),
                ("签名", 80),
                ("文件系统", 84),
                ("卷边界", 85),
                ("结构", 82),
                ("根目录", 83),
                ("状态", 136),
                ("起始 LBA", 105),
            ]
        ):
            self.listing.InsertColumn(i, name, width=width)
        self.listing.Bind(wx.EVT_LIST_ITEM_SELECTED, self.choose)
        self.listing.Bind(wx.EVT_LIST_ITEM_DESELECTED, self.choose)
        self.listing.Bind(wx.EVT_LIST_ITEM_ACTIVATED, self.open_volume)
        box.Add(self.listing, 1, wx.EXPAND | wx.ALL, 12)
        self.details = wx.TextCtrl(
            self, size=(-1, 90), style=wx.TE_MULTILINE | wx.TE_READONLY
        )
        self.details.SetValue(discovery.NOTE)
        box.Add(self.details, 0, wx.EXPAND | wx.LEFT | wx.RIGHT, 12)
        buttons = wx.BoxSizer(wx.HORIZONTAL)
        self.more = wx.Button(self, label="继续下一批")
        self.more.Bind(wx.EVT_BUTTON, self.resume)
        self.more.Disable()
        buttons.Add(self.more)
        buttons.AddStretchSpacer()
        self.browse = wx.Button(self, label="只读浏览所选候选卷")
        self.browse.Bind(wx.EVT_BUTTON, self.open_volume)
        self.browse.Disable()
        buttons.Add(self.browse, 0, wx.RIGHT, 8)
        close = wx.Button(self, wx.ID_CANCEL, "关闭")
        close.Bind(wx.EVT_BUTTON, self.dismiss)
        self.Bind(wx.EVT_CLOSE, self.dismiss)
        self.Bind(wx.EVT_CHAR_HOOK, self.key)
        buttons.Add(close)
        box.Add(buttons, 0, wx.EXPAND | wx.ALL, 12)
        self.SetSizerAndFit(box)
        self.SetMinSize(self.Size)
        self.CentreOnParent()
        self.Bind(wx.EVT_WINDOW_DESTROY, self.destroyed)

    def key(self, event):
        if event.GetKeyCode() == wx.WXK_ESCAPE and self.pending:
            self.cancel(event)
            return
        event.Skip()

    def dismiss(self, event):
        if self.pending:
            self.closing = True
            self.cancel(event)
            if isinstance(event, wx.CloseEvent) and event.CanVeto():
                event.Veto()
        else:
            self.EndModal(wx.ID_CANCEL)

    def destroyed(self, event):
        if event.GetEventObject() is self:
            self.cancel()
        event.Skip()

    def cancel(self, event=None):
        if self.pending:
            self.pending.set()
            self.task.cancel()
            if event:
                self.stop.Disable()
                self.status.SetLabel("正在取消…")

    def changed(self, event=None):
        self.batch = None
        self.listing.DeleteAllItems()
        self.browse.Disable()
        self.more.Disable()
        self.bar.SetValue(0)
        self.details.SetValue(discovery.NOTE)
        self.status.SetLabel("请核对范围后开始。")

    def resume(self, event):
        start = self.batch.report["next_start"]
        self.start.ChangeValue(str(start))
        self.run()

    def run(self, event=None):
        if self.pending:
            return
        self.changed()
        try:
            numbers = [
                ctrl.GetValue().strip() for ctrl in (self.start, self.end, self.budget)
            ]
            if not all(s.isdecimal() for s in numbers):
                raise ValueError("请填写十进制字节数")
            start, end, budget = map(int, numbers)
            discovery.validate(self.disk, start, end, budget)
        except ValueError as exc:
            self.status.SetLabel(str(exc))
            return
        self.pending = cancel = Event()
        self.status.SetLabel("正在查找并核对引导结构…")
        for ctrl in (self.start, self.end, self.budget, self.find):
            ctrl.Disable()
        self.stop.Enable()

        def update(done, total):
            if self and self.pending is cancel and not cancel.is_set():
                self.bar.SetValue(done * 1000 // total)
                self.status.SetLabel(f"已读 {done:,} / {total:,} B")

        last = -1

        def progress(done, total):
            nonlocal last
            if done == total or done == 0 or done - last >= 1 << 20:
                wx.CallAfter(update, done, total)
                last = done

        task = self.task = self.frame.pool.submit(
            lambda: discovery.find_volumes(
                self.disk,
                start,
                end,
                max_bytes=budget,
                cancel=cancel,
                progress=progress,
            ),
            resources(self.disk, self.frame.disks),
        )
        task.add_done_callback(
            lambda future: wx.CallAfter(self.finish, future) if self else None
        )

    def finish(self, task):
        if not self:
            return
        stop = self.pending
        self.pending = None
        if self.closing:
            self.EndModal(wx.ID_CANCEL)
            return
        for ctrl in (self.start, self.end, self.budget, self.find):
            ctrl.Enable()
        self.stop.Disable()
        try:
            if stop.is_set():
                raise CancelledError
            self.batch = task.result()
        except CancelledError:
            self.status.SetLabel("查找已取消，未保留本批结果。")
            return
        except Exception as exc:
            self.status.SetLabel("查找未完成")
            self.details.SetValue(str(exc))
            return
        r = self.batch.report
        self.more.Enable(r["next_start"] is not None)
        reason = {
            "hit_limit": "命中达到上限",
            "byte_budget": "已用完读取预算",
            None: "范围已查完",
        }[r["stop_reason"]]
        self.status.SetLabel(
            f"{reason}    已读 {r['bytes_read']:,} B    扫描至 {r['scanned_end']:,} B    命中 {r['matched']} 项"
        )
        self.listing.Freeze()
        try:
            for i, v in enumerate(r["candidates"]):
                self.listing.InsertItem(i, str(v["offset"]))
                for j, text in enumerate(
                    [
                        str(v["size"] or "—"),
                        v["signature"],
                        v["filesystem"] or "—",
                        flag(v["range_valid"]),
                        flag(v["structure_valid"]),
                        flag(v["directory_readable"]),
                        STATES[v["status"]],
                        str(v["lba"]),
                    ],
                    1,
                ):
                    self.listing.SetItem(i, j, text)
        finally:
            self.listing.Thaw()
        if r["matched"]:
            self.listing.Select(0)
            self.choose()

    def choose(self, event=None):
        i = self.listing.GetFirstSelected()
        if not self.batch or i < 0:
            self.browse.Disable()
            return
        r = self.batch.report
        v = r["candidates"][i]
        self.browse.Enable(v["can_browse"])
        lines = [
            v["reason"],
            f"镜像边界 {flag(v['image_bounds_valid'])}    搜索边界 {flag(v['range_valid'])}    55AA {'存在' if v['boot_marker'] else '缺失'}    当前布局 {r['layout']}",
        ]
        if v["existing_part"]:
            lines.append(f"已有分区序号 {v['existing_part']}")
        if v["partition_overlaps"]:
            lines.append(
                f"重叠分区 {v['partition_overlap_count']} 个，前 16 个序号 {v['partition_overlaps']}"
            )
        if v["candidate_overlaps"]:
            lines.append(f"重叠候选起点 (B) {v['candidate_overlaps']}")
        if v["same_boot_as"] is not None:
            lines.append(f"与 {v['same_boot_as']} B 处的引导扇区相同")
        if r["layout_warning"]:
            lines.append(r["layout_warning"])
        self.details.SetValue("\n".join([*lines, discovery.NOTE]))

    def open_volume(self, event=None):
        i = self.listing.GetFirstSelected()
        if i < 0 or not self.batch or not self.browse.IsEnabled():
            return
        try:
            self.selected = self.batch.volume(
                self.batch.report["candidates"][i]["offset"]
            )
        except (ValueError, OSError) as exc:
            self.details.SetValue(str(exc))
            self.browse.Disable()
            return
        self.EndModal(wx.ID_OK)
