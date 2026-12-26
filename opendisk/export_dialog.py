"""Read-only review and explicit, local confirmation of a selected batch."""

from threading import Event
import wx
from . import export
from .jobs import resources

LABELS = {
    "ready": "可导出",
    "failed": "失败",
    "not_processed": "未处理",
    "skipped": "跳过",
    "success": "成功",
}


class ExportDialog(wx.Dialog):
    def __init__(self, panel, *, scan=None, carved=None):
        super().__init__(
            panel.frame if scan is None and carved is None else panel,
            title="另存勾选文件 · 先预检，后确认",
            style=wx.DEFAULT_DIALOG_STYLE | wx.RESIZE_BORDER,
        )
        self.frame = panel.frame
        self.carved = carved
        self.disk, self.part, self.scan = (
            panel.disk,
            panel.part,
            panel.frame.directory_index if scan is None and carved is None else scan,
        )
        note_text = export.NOTE
        if carved is not None:
            from .deep import EXPORT_NOTE

            note_text = EXPORT_NOTE
        self.entries = list(panel.checked)
        self.pending = self.plan = self.result = None
        box = wx.BoxSizer(wx.VERTICAL)
        self.SetSizer(box)
        note = wx.StaticText(
            self,
            label=f"共 {len(self.entries)} 项，按文件名平铺至独立目录，不覆盖、不创建子目录。每批最多 100 项、64 MiB。\n"
            + note_text,
        )
        box.Add(note, 0, wx.ALL, 12)
        line = wx.BoxSizer(wx.HORIZONTAL)
        self.path = wx.TextCtrl(self, style=wx.TE_READONLY)
        self.pick = wx.Button(self, label="选择目录并预检…")
        self.pick.Bind(wx.EVT_BUTTON, self.choose)
        line.Add(self.path, 1, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 8)
        line.Add(self.pick)
        box.Add(line, 0, wx.EXPAND | wx.LEFT | wx.RIGHT, 12)
        self.listing = wx.ListCtrl(
            self, style=wx.LC_REPORT | wx.LC_SINGLE_SEL, size=(875, 250)
        )
        for i, (name, size) in enumerate(
            [
                ("文件名", 200),
                ("候选起点 (B)" if carved is not None else "记录偏移 (B)", 108),
                ("来源", 66),
                ("大小 (B)", 92),
                ("状态", 76),
                ("依据", 320),
                ("分配状态", 100),
                ("内容 SHA-256", 470),
            ]
        ):
            self.listing.InsertColumn(i, name, width=size)
        for i, offset in enumerate(self.entries):
            self.listing.InsertItem(i, panel.checked[offset])
            self.listing.SetItem(i, 1, str(offset))
            self.listing.SetItem(i, 4, "未预检")
        box.Add(self.listing, 1, wx.EXPAND | wx.ALL, 12)
        self.bar = wx.Gauge(self, range=len(self.entries))
        box.Add(self.bar, 0, wx.EXPAND | wx.LEFT | wx.RIGHT, 12)
        self.status = wx.StaticText(
            self, label="请选择已存在的独立本地目录。预检不会创建文件。"
        )
        box.Add(self.status, 0, wx.ALL, 12)
        self.consent = wx.CheckBox(self, label="已核对清单和目标，仅新建预检通过的文件")
        self.consent.Disable()
        self.consent.Bind(wx.EVT_CHECKBOX, self.update)
        box.Add(self.consent, 0, wx.LEFT | wx.RIGHT, 12)
        line = wx.BoxSizer(wx.HORIZONTAL)
        self.stop = wx.Button(self, label="取消任务")
        self.stop.Bind(wx.EVT_BUTTON, self.cancel)
        self.stop.Disable()
        self.commit = wx.Button(self, label="确认导出")
        self.commit.Disable()
        self.commit.Bind(wx.EVT_BUTTON, self.submit)
        self.close = wx.Button(self, wx.ID_CANCEL, "关闭")
        self.close.Bind(wx.EVT_BUTTON, self.dismiss)
        self.Bind(wx.EVT_CLOSE, self.dismiss)
        self.Bind(wx.EVT_CHAR_HOOK, self.key)
        line.Add(self.stop)
        line.AddStretchSpacer()
        line.Add(self.commit, 0, wx.RIGHT, 10)
        line.Add(self.close)
        box.Add(line, 0, wx.EXPAND | wx.ALL, 12)
        self.SetSizerAndFit(box)
        self.SetMinSize(self.GetSize())
        self.CentreOnParent()

    def key(self, event):
        if event.GetKeyCode() == wx.WXK_ESCAPE and self.pending:
            self.cancel()
            return
        event.Skip()

    def dismiss(self, event):
        if self.pending:
            self.cancel()
            if isinstance(event, wx.CloseEvent) and event.CanVeto():
                event.Veto()
        else:
            self.EndModal(wx.ID_CANCEL)

    def cancel(self, event=None):
        if self.pending:
            self.pending.set()
            self.status.SetLabel("正在取消，已提交的文件将保留…")
            self.stop.Disable()

    def update(self, event=None):
        self.commit.Enable(
            bool(
                self.plan
                and not self.pending
                and self.consent.GetValue()
                and self.plan.report["confirmation"]
            )
        )

    def choose(self, event=None):
        with wx.DirDialog(
            self, "选择独立目标目录", style=wx.DD_DEFAULT_STYLE | wx.DD_DIR_MUST_EXIST
        ) as picker:
            if picker.ShowModal() == wx.ID_OK:
                self.review(picker.GetPath())

    def review(self, folder):
        if self.pending:
            return
        self.path.ChangeValue(str(folder))
        self.plan = None
        self.run(None, folder)

    def submit(self, event=None):
        if (
            self.commit.IsEnabled()
            and self.consent.GetValue()
            and self.plan
            and not self.pending
        ):
            self.run(self.plan, None)

    def run(self, plan, folder):
        self.result = None
        self.pending = stop = Event()
        self.consent.SetValue(False)
        for ctrl in (self.commit, self.pick, self.consent, self.close):
            ctrl.Disable()
        self.stop.Enable()
        self.bar.SetValue(0)
        self.status.SetLabel(
            "正在复核并逐项导出…" if plan else "正在预检所选文件与目标目录…"
        )

        def update(done, total):
            if self and self.pending is stop:
                self.bar.SetRange(total)
                self.bar.SetValue(done)

        def progress(i, n):
            wx.CallAfter(update, i, n)

        def work():
            if plan:
                return export.execute(
                    plan, plan.report["confirmation"], cancel=stop, progress=progress
                )
            return export.preflight(
                self.disk,
                self.entries,
                self.part,
                destination=folder,
                scan=self.scan,
                carved=self.carved,
                cancel=stop,
                progress=progress,
            )

        future = self.frame.pool.submit(work, resources(self.disk, self.frame.disks))
        future.add_done_callback(lambda f: wx.CallAfter(self.finish, f))

    def finish(self, task):
        if not self:
            return
        stop = self.pending
        self.pending = self.plan = None
        self.stop.Disable()
        self.close.Enable()
        self.pick.Enable()
        try:
            value = task.result()
        except Exception as exc:
            self.status.SetLabel(f"任务未完成，请复核目标目录。{exc}")
            return
        if isinstance(value, export.Plan):
            if not stop.is_set() and value.report["confirmation"]:
                self.plan = value
                self.consent.Enable()
            value = value.report
        self.result = value
        self.listing.Freeze()
        try:
            for i, r in enumerate(value["items"]):
                for j, text in enumerate(
                    [
                        r["name"] or r["source_name"] or "—",
                        str(r["entry_offset"]),
                        "候选"
                        if self.carved
                        else {True: "删除", False: "现存", None: "未知"}[r["deleted"]],
                        str(r["size"]) if r["size"] is not None else "—",
                        LABELS[r["status"]],
                        r["reason"],
                        r["allocation"] or "—",
                        r["sha256"] or "—",
                    ]
                ):
                    self.listing.SetItem(i, j, text)
        finally:
            self.listing.Thaw()
        c = value["counts"]
        summary = "    ".join(f"{LABELS[key]} {n}" for key, n in c.items() if n)
        title = "预检完成" if value["phase"] == "preflight" else "导出结束"
        if value["cancelled"]:
            title = "已取消"
        if value["partial"]:
            title += " · 部分结果"
        amount = value["ready_bytes"] + value["exported_bytes"]
        self.status.SetLabel(f"{title}    {summary}    {amount:,} B")
        self.Layout()
