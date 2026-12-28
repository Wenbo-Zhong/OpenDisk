"""Synchronized RAW byte ranges and sector navigation."""

from concurrent.futures import CancelledError
from threading import Event

import wx

from . import compare
from .jobs import resources

REGIONS = ("custom", "mbr", "primary", "backup")
PAGE_SIZE = 50


class CompareDialog(wx.Dialog):
    def __init__(self, frame):
        super().__init__(
            frame, title="只读比较镜像", style=wx.DEFAULT_DIALOG_STYLE | wx.RESIZE_BORDER
        )
        self.frame = frame
        self.left = frame.disk
        self.choices = [d for d in frame.disks if compare.eligible(d)]
        self.task = self.stop = self.report = self.jump = None
        self.skip = 0
        self.closing = False
        box = wx.BoxSizer(wx.VERTICAL)
        self.SetSizer(box)

        def add(control, weight=0):
            box.Add(control, weight, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.TOP, 10)

        def button(line, label, fn):
            control = wx.Button(self, label=label)
            control.Bind(wx.EVT_BUTTON, lambda e: fn())
            line.Add(control, 0, wx.RIGHT, 5)
            return control

        def source(d):
            return f"{d.name}  ·  {d.sector} B/扇区  ·  {d.size:,} B  ·  {d.path.parent}"

        add(wx.StaticText(self, label="左侧为当前镜像。请用主窗口的“打开镜像”添加右侧文件，也可选择同一镜像的不同起点。"))
        origin = wx.TextCtrl(self, value="左   " + source(self.left), style=wx.TE_READONLY)
        origin.SetToolTip(str(self.left.path))
        origin.SetName("左侧镜像")
        add(origin)
        self.other = wx.Choice(self, choices=["右   " + source(d) for d in self.choices])
        self.other.SetName("右侧镜像")
        self.other.SetMinSize((1, -1))
        self.other.SetSelection(next(
            (i for i, d in enumerate(self.choices) if d.identity[:2] != self.left.identity[:2]), 0
        ))
        add(self.other)
        self.region = wx.Choice(self, choices=[
            "自定义字节范围", "首 512 B（MBR）", "标准 GPT 主表", "标准 GPT 备份表",
        ])
        self.region.SetSelection(0)
        self.region.SetName("比较范围")
        line = wx.BoxSizer(wx.HORIZONTAL)
        line.Add(self.region, 0, wx.RIGHT, 8)
        offset = frame.lba * self.left.sector

        def field(label, value):
            line.Add(wx.StaticText(self, label=label), 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 4)
            ctrl = wx.TextCtrl(self, value=str(value))
            ctrl.SetName(label)
            ctrl.Bind(wx.EVT_TEXT, self.clear)
            line.Add(ctrl, 1, wx.RIGHT, 6)
            return ctrl

        self.start = field("左起点 B", offset)
        self.right_start = field("右起点 B", offset)
        self.length = field("长度 B", min(self.left.sector, self.left.size - offset))
        self.fields = (self.start, self.right_start, self.length)
        add(line)
        add(wx.StaticText(self, label="每侧最多 4 MiB，按相对位置逐字节比较。GPT 预设仅定位固定范围，不判断结构是否有效。"))
        controls = wx.BoxSizer(wx.HORIZONTAL)
        self.go = button(controls, "比较", self.run)
        self.cancel_btn = button(controls, "取消任务", self.cancel)
        self.status = wx.StaticText(self, style=wx.ST_ELLIPSIZE_END | wx.ST_NO_AUTORESIZE)
        controls.Add(self.status, 1, wx.ALIGN_CENTER_VERTICAL | wx.LEFT, 5)
        add(controls)
        self.rows = wx.ListCtrl(self, style=wx.LC_REPORT | wx.LC_SINGLE_SEL)
        self.rows.SetName("连续差异段")
        for i, (label, width) in enumerate((
            ("差异段", 72), ("长度 B", 90), ("左起点 B", 144), ("左 LBA + B", 156),
            ("右起点 B", 144), ("右 LBA + B", 156),
        )):
            self.rows.InsertColumn(i, label, width=self.FromDIP(width))
        add(self.rows, 1)
        style = wx.TE_MULTILINE | wx.TE_READONLY | wx.HSCROLL
        self.preview = wx.TextCtrl(self, size=self.FromDIP((-1, 64)), style=style)
        self.hashes = wx.TextCtrl(self, size=self.FromDIP((-1, 64)), style=style)
        self.preview.SetName("左右差异段前 16 字节，十六进制")
        self.hashes.SetName("左右范围 SHA-256")
        add(self.preview)
        add(self.hashes)
        footer = wx.BoxSizer(wx.HORIZONTAL)
        self.prev = button(footer, "上一页", lambda: self.page(False))
        self.next = button(footer, "下一页", lambda: self.page(True))
        footer.AddStretchSpacer()
        self.to_left = button(footer, "定位左侧扇区", lambda: self.locate("left"))
        self.to_right = button(footer, "定位右侧扇区", lambda: self.locate("right"))
        close = wx.Button(self, wx.ID_CANCEL, "关闭")
        close.Bind(wx.EVT_BUTTON, self.dismiss)
        self.Bind(wx.EVT_CLOSE, self.dismiss)
        footer.Add(close)
        box.Add(footer, 0, wx.EXPAND | wx.ALL, 10)
        self.other.Bind(wx.EVT_CHOICE, self.change)
        self.region.Bind(wx.EVT_CHOICE, self.change)
        self.rows.Bind(wx.EVT_LIST_ITEM_SELECTED, self.select)
        self.rows.Bind(wx.EVT_LIST_ITEM_DESELECTED, self.select)
        self.SetMinClientSize(self.FromDIP((800, 470)))
        self.SetClientSize(self.FromDIP((860, 575)))
        self.CentreOnParent()
        self.change()

    @property
    def right(self):
        return self.choices[self.other.GetSelection()]

    def change(self, event=None):
        self.other.SetToolTip(str(self.right.path))
        region = REGIONS[self.region.GetSelection()]
        self.clear()
        if region != "custom":
            try:
                values = compare.bounds(self.left, self.right, region)
            except ValueError as exc:
                values = ("", "", "")
                self.message(str(exc))
                self.go.Disable()
            for ctrl, value in zip(self.fields, values):
                ctrl.ChangeValue(str(value))

    def message(self, text):
        self.status.SetLabelText(text)
        self.status.SetToolTip(text)

    def clear(self, event=None):
        self.report = None
        self.rows.DeleteAllItems()
        self.preview.Clear()
        self.hashes.Clear()
        self.message("确认两侧起点和长度后点击“比较”。")
        self.update_buttons()

    def update_buttons(self):
        ready = self.task is None
        for ctrl in (self.other, self.region, self.go):
            ctrl.Enable(ready)
        for field in self.fields:
            field.Enable(ready and self.region.GetSelection() == 0)
        self.cancel_btn.Enable(not ready)
        self.prev.Enable(bool(self.report and self.skip > 0))
        self.next.Enable(bool(self.report and self.report["next_skip"] is not None))
        self.select()

    def cancel(self):
        if self.task is not None:
            self.stop.set()
            self.task.cancel()
            self.cancel_btn.Disable()
            self.message("正在取消…")

    def dismiss(self, event):
        if self.task is None:
            self.EndModal(wx.ID_CANCEL)
            return
        self.closing = True
        self.cancel()
        if isinstance(event, wx.CloseEvent) and event.CanVeto():
            event.Veto()

    def page(self, forward):
        if self.report and self.task is None:
            skip = self.report["next_skip"] if forward else self.skip - PAGE_SIZE
            if skip is not None and skip >= 0:
                self.run(skip, previous=self.report)

    def run(self, skip=0, previous=None):
        if self.task is not None:
            return
        self.clear()
        options = dict(region=REGIONS[self.region.GetSelection()])
        if options["region"] == "custom":
            try:
                start, other, length = (int(ctrl.GetValue(), 10) for ctrl in self.fields)
            except ValueError:
                self.message("两侧起点和长度均须为十进制整数，单位为字节。")
                return
            options.update(start=start, right_start=other, length=length)
        self.skip = skip
        left, right = self.left, self.right
        stop = self.stop = Event()
        self.message("正在比较…")

        def update(done, total):
            if self and self.stop is stop and not stop.is_set() and self.task is not None:
                self.message(f"每侧已比较 {done:,} / {total:,} B")

        def progress(done, total):
            if total > compare.CHUNK and not stop.is_set():
                wx.CallAfter(update, done, total)

        def work():
            result = compare.compare_images(
                left, right, **options, skip=skip, limit=PAGE_SIZE, cancel=stop, progress=progress
            )
            if previous and any(previous[side] != result[side] for side in ("left", "right")):
                raise ValueError("比较范围或内容已变化，请重新核对镜像。")
            return result

        keys = resources(left, self.frame.disks) + resources(right, self.frame.disks)
        self.task = self.frame.pool.submit(work, keys)
        self.update_buttons()
        self.task.add_done_callback(lambda f: wx.CallAfter(self.finish, f))

    def finish(self, task):
        if not self or self.frame.closed or task is not self.task:
            return
        self.task = None
        if self.closing:
            self.EndModal(wx.ID_CANCEL)
            return
        try:
            if self.stop.is_set():
                raise CancelledError()
            self.report = task.result()
        except CancelledError:
            self.message("已取消比较。")
        except Exception as exc:
            self.message(str(exc))
        else:
            data = self.report
            total = data["total_runs"]
            message = f'{data["length"]:,} B 范围内一致'
            if total:
                end = self.skip + len(data["runs"])
                message = f'共 {data["changed_bytes"]:,} B 不同，显示第 {self.skip+1}–{end} 段，共 {total:,} 段'
            self.message(message)
            self.hashes.ChangeValue("\n".join(
                f'{label}范围 SHA-256  {data[key]["sha256"]}'
                for label, key in (("左", "left"), ("右", "right"))
            ))
            for i, row in enumerate(data["runs"]):
                self.rows.InsertItem(i, str(self.skip + i + 1))
                self.rows.SetItem(i, 1, str(row["length"]))
                for col, side in ((2, "left"), (4, "right")):
                    item = row[side]
                    self.rows.SetItem(i, col, str(item["offset"]))
                    self.rows.SetItem(i, col + 1, f'{item["lba"]} + {item["within_sector"]}')
            if data["runs"]:
                self.rows.Select(0)
        self.update_buttons()

    def select(self, event=None):
        index = self.rows.GetFirstSelected()
        active = bool(self.report and index >= 0)
        self.to_left.Enable(active)
        self.to_right.Enable(active)
        if active:
            row = self.report["runs"][index]
            self.preview.ChangeValue("\n".join(
                f'{label}   {bytes.fromhex(row[key]["hex"]).hex(" ").upper()}'
                + (" …" if row["length"] > compare.PREVIEW else "")
                for label, key in (("左", "left"), ("右", "right"))
            ))
        else:
            self.preview.Clear()

    def locate(self, side):
        index = self.rows.GetFirstSelected()
        if self.report and index >= 0:
            offset = self.report["runs"][index][side]["offset"]
            disk = self.left if side == "left" else self.right
            if disk is not self.frame.disk and self.frame.directory_index is not None:
                if wx.MessageBox(
                    "切换镜像会释放当前目录索引并清空文件勾选。是否继续？",
                    "定位差异扇区", wx.YES_NO | wx.NO_DEFAULT | wx.ICON_WARNING, self,
                ) != wx.YES:
                    return
            self.jump = (disk, offset)
            self.EndModal(wx.ID_OK)
