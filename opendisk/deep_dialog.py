"""One bounded batch at a time. Checkpoints are portable text, never paths."""

from concurrent.futures import CancelledError
from threading import Event

import wx

from . import deep
from .export_dialog import ExportDialog
from .jobs import resources

STOP = {
    None: "范围扫描完成",
    "cancelled": "已停止，可用检查点继续",
    "hit_limit": "达到命中上限",
    "byte_budget": "已用完本批预算",
    "probe_budget": "达到结构检查预算",
    "decode_limit": "达到解码次数上限",
    "increase_budget": "请调高读取预算后继续",
}
STRUCTURE = {
    "unknown": "未知",
    "failed": "不通过",
    "passed": "通过",
    "incomplete": "不完整",
}
DECODE = {
    "not_checked": "未检查",
    "decoded": "完整解码通过",
    "decode_failed": "解码失败",
}


class DeepDialog(wx.Dialog):
    def __init__(self, frame):
        super().__init__(
            frame,
            title="文件特征深度扫描  ·  JPEG / PNG",
            style=wx.DEFAULT_DIALOG_STYLE | wx.RESIZE_BORDER,
        )
        self.frame, self.disk, self.part = frame, frame.disk, None
        self.pending = self.batch = self.export_dialog = None
        self.checked = {}
        box = wx.BoxSizer(wx.VERTICAL)
        self.SetSizer(box)

        def add(item, weight=0):
            box.Add(item, weight, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.TOP, 12)

        def button(line, text, fn):
            ctrl = wx.Button(self, label=text)
            ctrl.Bind(wx.EVT_BUTTON, fn)
            line.Add(ctrl, 0, wx.ALIGN_CENTER_VERTICAL | wx.LEFT, 6)
            return ctrl

        title = wx.StaticText(self, style=wx.ST_ELLIPSIZE_END | wx.ST_NO_AUTORESIZE)
        title.SetLabelText(
            f"{self.disk.name}    ·    {self.disk.size:,} B    ·    含起点，不含终点，无需扇区对齐"
        )
        add(title)
        add(
            wx.StaticText(
                self,
                label="每批读取 512 B–64 MiB，最多检查 100 个签名、解码 4 张图片。单张最多 4 MiB、1600 万像素、8 秒。",
            )
        )
        line = wx.BoxSizer(wx.HORIZONTAL)

        def field(label, value):
            line.Add(
                wx.StaticText(self, label=label),
                0,
                wx.ALIGN_CENTER_VERTICAL | wx.RIGHT,
                5,
            )
            ctrl = wx.TextCtrl(self, value=str(value), size=(120, -1))
            ctrl.SetMaxLength(20)
            line.Add(ctrl, 1, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 10)
            return ctrl

        self.start = field("起点 (B)", 0)
        self.end = field("终点 (B)", self.disk.size)
        self.budget = field("读取预算 (B)", deep.DEFAULT_BYTES)
        self.start.Bind(wx.EVT_TEXT, self.update)
        self.end.Bind(wx.EVT_TEXT, self.update)
        line.Add(
            wx.StaticText(self, label="条数"), 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 5
        )
        self.limit = wx.SpinCtrl(
            self, min=1, max=deep.MAX_HITS, initial=25, size=(76, -1)
        )
        line.Add(self.limit, 0, wx.ALIGN_CENTER_VERTICAL)
        add(line)
        line = wx.BoxSizer(wx.HORIZONTAL)
        line.Add(
            wx.StaticText(self, label="检查点"),
            0,
            wx.ALIGN_CENTER_VERTICAL | wx.RIGHT,
            6,
        )
        self.token = wx.TextCtrl(self)
        self.token.SetHint(
            "自动填入下一批检查点。下次打开同一镜像，填回原范围并粘贴检查点即可继续"
        )
        self.token.Bind(wx.EVT_TEXT, self.update)
        line.Add(self.token, 1, wx.ALIGN_CENTER_VERTICAL)
        self.copy = button(line, "复制", self.copy_token)
        self.first = button(line, "从头扫描", lambda _: self.run(False))
        self.more = button(line, "使用检查点继续", lambda _: self.run(True))
        add(line)
        self.bar = wx.Gauge(self, range=1000)
        add(self.bar)
        self.status = wx.StaticText(
            self, label="核对范围后开始。每批单独显示，请先处理本批选择再继续。"
        )
        add(self.status)
        self.listing = wx.ListCtrl(self, style=wx.LC_REPORT | wx.LC_SINGLE_SEL)
        self.listing.EnableCheckBoxes()
        for j, (name, width) in enumerate(
            [
                ("签名起点 (B)", 135),
                ("格式", 65),
                ("连续长度 (B)", 110),
                ("结构", 85),
                ("像素解码", 120),
                ("重叠", 66),
                ("可另存", 72),
                ("尺寸", 110),
                ("判定依据", 375),
            ]
        ):
            self.listing.InsertColumn(j, name, width=width)
        for event in (wx.EVT_LIST_ITEM_CHECKED, wx.EVT_LIST_ITEM_UNCHECKED):
            self.listing.Bind(event, self.mark)
        self.listing.Bind(wx.EVT_LIST_ITEM_SELECTED, self.select)
        add(self.listing, 1)
        self.details = wx.TextCtrl(
            self, size=(-1, self.FromDIP(84)), style=wx.TE_MULTILINE | wx.TE_READONLY
        )
        self.details.ChangeValue(deep.NOTE)
        add(self.details)
        line = wx.BoxSizer(wx.HORIZONTAL)
        self.stop = button(line, "停止并保留进度", self.cancel)
        line.AddStretchSpacer()
        self.save = button(line, "预检并另存…", self.review)
        button(line, "关闭", self.dismiss)
        add(line)
        box.AddSpacer(12)
        self.Bind(wx.EVT_CLOSE, self.dismiss)
        self.Bind(wx.EVT_CHAR_HOOK, self.key)
        self.SetMinSize(self.FromDIP((825, 510)))
        self.SetSize(self.FromDIP((940, 600)))
        self.CentreOnParent()
        self.update()

    def update(self, event=None):
        idle = self.pending is None
        for ctrl in (
            self.first,
            self.start,
            self.end,
            self.budget,
            self.limit,
            self.token,
            self.listing,
        ):
            ctrl.Enable(idle)
        self.stop.Enable(not idle)
        self.more.Enable(idle and bool(self.token.GetValue().strip()))
        self.copy.Enable(self.more.IsEnabled())
        same = bool(
            self.batch
            and self.start.GetValue().strip() == str(self.batch.report["start"])
            and self.end.GetValue().strip() == str(self.batch.report["end"])
        )
        self.save.Enable(idle and same and bool(self.checked))
        self.save.SetLabel(f"预检并另存 ({len(self.checked)})…")
        self.Layout()

    def copy_token(self, event):
        self.token.SetSelection(-1, -1)
        self.token.Copy()

    def dismiss(self, event=None):
        if self.pending:
            self.cancel()
            if isinstance(event, wx.CloseEvent) and event.CanVeto():
                event.Veto()
        else:
            self.EndModal(wx.ID_CANCEL)

    def key(self, event):
        if event.GetKeyCode() == wx.WXK_ESCAPE:
            self.dismiss()
        else:
            event.Skip()

    def cancel(self, event=None):
        if self.pending:
            self.pending.set()
            self.stop.Disable()
            self.status.SetLabelText("正在停止，已完成的候选将保留…")

    def run(self, resume=False):
        if self.pending:
            return
        token = self.token.GetValue().strip() if resume else None
        if resume and not token:
            return
        try:
            values = [c.GetValue().strip() for c in (self.start, self.end, self.budget)]
            if not all(x.isdecimal() for x in values):
                raise ValueError("范围和预算请使用十进制整数")
            start, end, budget = map(int, values)
            limit = self.limit.GetValue()
            deep.validate(self.disk, start, end, budget, limit)
        except ValueError as exc:
            self.status.SetLabelText(str(exc))
            return
        stop = self.pending = Event()
        self.update()
        self.bar.SetValue(0)
        self.status.SetLabelText("正在读取并验证候选…")

        def show(done, total):
            if self and self.pending is stop and not stop.is_set():
                self.bar.SetValue(done * 1000 // total)
                self.status.SetLabelText(
                    f"已读 {done:,} / {total:,} B    正在检查连续结构与像素…"
                )

        last = -1

        def progress(done, total):
            nonlocal last
            if done in (0, total) or done - last >= 1 << 20:
                last = done
                wx.CallAfter(show, done, total)

        disk = self.disk
        self.task = self.frame.pool.submit(
            lambda: deep.scan(
                disk,
                start,
                end,
                max_bytes=budget,
                limit=limit,
                checkpoint=token,
                cancel=stop,
                progress=progress,
            ),
            resources(disk, self.frame.disks),
        )
        self.task.add_done_callback(lambda f: wx.CallAfter(self.finish, f))

    def finish(self, task):
        if not self:
            return
        self.pending = None
        self.batch = None
        self.checked.clear()
        self.listing.DeleteAllItems()
        self.details.ChangeValue(deep.NOTE)
        try:
            self.batch = task.result()
        except CancelledError:
            self.status.SetLabelText("已停止，原检查点仍有效。")
        except Exception as exc:
            self.status.SetLabelText("扫描未完成，请核对检查点与镜像。")
            self.details.ChangeValue(str(exc))
        else:
            r = self.batch.report
            self.token.ChangeValue(r["checkpoint"] or "")
            if r["complete"]:
                self.bar.SetValue(1000)
            msg = f"{STOP[r['stop_reason']]}    本批起点 {r['batch_start']:,} B    已读 {r['bytes_read']:,} B    命中 {r['matched']} 项"
            if r["pending"]:
                msg += (
                    f"    待核对 {r['pending']['format']} @ {r['pending']['offset']} B"
                )
            self.status.SetLabelText(msg)
            for i, row in enumerate(r["candidates"]):
                self.listing.InsertItem(i, str(row["offset"]))
                dims = f"{row['width']} × {row['height']}" if row["width"] else "—"
                values = [
                    row["format"],
                    str(row["size"] or "未知"),
                    STRUCTURE[row["structure"]],
                    DECODE[row["decode"]],
                    "是" if row["overlap"] else "未见",
                    "是" if row["exportable"] else "否",
                    dims,
                    row["message"],
                ]
                for j, value in enumerate(values, 1):
                    self.listing.SetItem(i, j, value)
            if r["matched"]:
                self.listing.Select(0)
                self.select()
        self.update()

    def select(self, event=None):
        i = self.listing.GetFirstSelected()
        if self.batch and i >= 0:
            row = self.batch.report["candidates"][i]
            self.details.ChangeValue(
                row["message"]
                + "\n"
                + deep.NOTE
                + "\nSHA-256   "
                + (row["sha256"] or "未计算")
            )

    def mark(self, event):
        if not self.batch:
            return
        i = event.GetIndex()
        offset = self.batch.report["candidates"][i]["offset"]
        if self.listing.IsItemChecked(i):
            span = self.batch.spans.get(offset)
            if not span:
                self.listing.CheckItem(i, False)
                self.details.ChangeValue(deep.EXPORT_NOTE)
                return
            self.checked[offset] = span.name
        else:
            self.checked.pop(offset, None)
        self.update()

    def review(self, event=None):
        if (
            not self.checked
            or self.pending
            or not self.batch
            or not self.save.IsEnabled()
        ):
            return
        with ExportDialog(self, carved=self.batch) as dialog:
            self.export_dialog = dialog
            try:
                dialog.ShowModal()
            finally:
                self.export_dialog = None
