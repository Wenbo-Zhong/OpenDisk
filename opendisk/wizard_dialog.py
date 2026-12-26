"""Guided review. The original file browser remains available as professional mode."""

from concurrent.futures import CancelledError
from dataclasses import replace
from threading import Event

import wx

from . import image, search, wizard
from .discovery_dialog import DiscoveryDialog
from .export_dialog import ExportDialog, LABELS
from .jobs import resources


def button(parent, line, text, action):
    ctrl = wx.Button(parent, label=text)
    ctrl.Bind(wx.EVT_BUTTON, action)
    line.Add(ctrl, 0, wx.LEFT | wx.ALIGN_CENTER_VERTICAL, 7)
    return ctrl


def table(parent, box, columns):
    listing = wx.ListCtrl(parent, style=wx.LC_REPORT | wx.LC_SINGLE_SEL)
    for i, (title, width) in enumerate(columns):
        listing.InsertColumn(i, title, width=width)
    box.Add(listing, 1, wx.EXPAND | wx.TOP | wx.BOTTOM, 8)
    return listing


def cells(listing, i, *values):
    listing.InsertItem(i, str(values[0]))
    for j, text in enumerate(values[1:], 1):
        listing.SetItem(i, j, str(text))


class RecoveryDialog(wx.Dialog):
    def __init__(self, frame):
        super().__init__(
            frame,
            title="恢复向导  ·  原始镜像只读",
            style=wx.DEFAULT_DIALOG_STYLE | wx.RESIZE_BORDER,
        )
        self.frame = frame
        self.disk = frame.disk
        self.part = self.scan = self.pending = self.result = self.discovery = None
        self.closing = self.restoring = False
        self.checked = {}
        self.rows = []
        self.request = None
        self.next_offset = None
        box = wx.BoxSizer(wx.VERTICAL)
        self.SetSizer(box)
        self.heading = wx.StaticText(self)
        self.heading.SetForegroundColour("#153a62")
        self.heading.SetFont(wx.Font(wx.FontInfo(14).Bold()))
        box.Add(self.heading, 0, wx.LEFT | wx.TOP, 16)
        self.source = wx.StaticText(
            self, style=wx.ST_ELLIPSIZE_END | wx.ST_NO_AUTORESIZE
        )
        box.Add(self.source, 0, wx.EXPAND | wx.TOP | wx.LEFT | wx.RIGHT, 12)
        self.book = wx.Simplebook(self)
        box.Add(self.book, 1, wx.EXPAND | wx.ALL, 12)
        self.make_start()
        self.make_files()
        self.make_summary()
        box.Add(wx.StaticLine(self), 0, wx.EXPAND)
        self.status = wx.StaticText(
            self, style=wx.ST_NO_AUTORESIZE | wx.ST_ELLIPSIZE_END
        )
        box.Add(self.status, 0, wx.EXPAND | wx.ALL, 12)
        line = wx.BoxSizer(wx.HORIZONTAL)
        self.expert = button(self, line, "专业模式", self.professional)
        self.stop = button(self, line, "取消任务", self.cancel)
        line.AddStretchSpacer()
        self.back = button(self, line, "上一步", self.previous)
        self.forward = button(self, line, "下一步", self.advance)
        self.close = button(self, line, "关闭", self.dismiss)
        box.Add(line, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 12)
        self.Bind(wx.EVT_CLOSE, self.dismiss)
        self.Bind(wx.EVT_CHAR_HOOK, self.key)
        self.SetMinSize(self.FromDIP((770, 530)))
        self.SetSize(self.FromDIP((900, 615)))
        self.CentreOnParent()
        self.select_scenario()
        self.show_step(0)

    def page(self):
        page = wx.Panel(self.book)
        box = wx.BoxSizer(wx.VERTICAL)
        page.SetSizer(box)
        self.book.AddPage(page, "")
        return page, box

    def make_start(self):
        page, box = self.page()
        self.scenarios = wx.RadioBox(
            page,
            label="遇到了什么问题？",
            choices=list(wizard.TITLES.values()),
            majorDimension=1,
            style=wx.RA_SPECIFY_ROWS,
        )
        self.scenarios.Bind(wx.EVT_RADIOBOX, self.select_scenario)
        box.Add(self.scenarios, 0, wx.EXPAND | wx.TOP, 10)
        self.description = wx.StaticText(page)
        box.Add(self.description, 0, wx.EXPAND | wx.ALL, 14)
        box.Add(wx.StaticText(page, label="检查范围"), 0, wx.TOP, 12)
        volumes = [
            f"分区 {i}    {p.name}    起点 {p.offset:,} B    长度 {p.size:,} B"
            for i, p in enumerate(self.disk.parts, 1)
        ] or ["从镜像起点读取文件系统"]
        self.volume = wx.Choice(page, choices=volumes)
        self.volume.SetSelection(max(0, self.frame.part_index))
        box.Add(self.volume, 0, wx.EXPAND | wx.TOP, 6)
        self.range_hint = wx.StaticText(page)
        box.Add(self.range_hint, 0, wx.TOP, 8)
        box.AddStretchSpacer()
        box.Add(
            wx.StaticText(
                page,
                label="先查找记录，再预览内容、勾选文件并核对清单。\n"
                "如需查看目录树、图片、数据段或备用流，随时可转到专业模式。",
            ),
            0,
            wx.BOTTOM,
            16,
        )

    def make_files(self):
        page, box = self.page()
        self.advice = wx.TextCtrl(
            page,
            style=wx.TE_READONLY | wx.TE_MULTILINE | wx.BORDER_NONE,
            size=(-1, self.FromDIP(49)),
        )
        self.advice.SetBackgroundColour(page.GetBackgroundColour())
        box.Add(self.advice, 0, wx.EXPAND | wx.BOTTOM, 5)
        line = wx.BoxSizer(wx.HORIZONTAL)
        self.query = wx.TextCtrl(page, style=wx.TE_PROCESS_ENTER)
        self.query.SetHint("输入路径或文件名")
        self.query.SetMaxLength(256)
        self.query.Bind(wx.EVT_TEXT_ENTER, self.apply)
        self.query.Bind(wx.EVT_TEXT, self.update)
        line.Add(self.query, 1, wx.ALIGN_CENTER_VERTICAL)
        self.all_files = wx.CheckBox(page, label="含已关联文件")
        self.all_files.Bind(wx.EVT_CHECKBOX, self.apply)
        line.Add(self.all_files, 0, wx.ALIGN_CENTER_VERTICAL | wx.LEFT, 10)
        button(page, line, "筛选", self.apply)
        self.prev_page = button(page, line, "上一页", self.turn)
        self.next_page = button(page, line, "下一页", self.turn)
        box.Add(line, 0, wx.EXPAND)
        self.listing = table(
            page,
            box,
            [
                ("勾选文件 · 路径", 330),
                ("记录状态", 80),
                ("目录关联", 90),
                ("大小 (B)", 98),
                ("记录偏移 (B)", 121),
                ("修改时间", 215),
            ],
        )
        self.listing.EnableCheckBoxes()
        for event in (wx.EVT_LIST_ITEM_CHECKED, wx.EVT_LIST_ITEM_UNCHECKED):
            self.listing.Bind(event, self.mark)
        self.listing.Bind(wx.EVT_LIST_ITEM_SELECTED, self.selection)
        self.listing.Bind(wx.EVT_LIST_ITEM_DESELECTED, self.selection)
        self.listing.Bind(wx.EVT_LIST_ITEM_ACTIVATED, self.peek)
        line = wx.BoxSizer(wx.HORIZONTAL)
        self.count = wx.StaticText(page)
        line.Add(self.count, 1, wx.ALIGN_CENTER_VERTICAL)
        self.clear = button(page, line, "清空勾选", self.clear_selection)
        box.Add(line, 0, wx.EXPAND | wx.BOTTOM, 5)
        line = wx.BoxSizer(wx.HORIZONTAL)
        line.Add(
            wx.StaticText(page, label="文件内偏移 (B)"), 0, wx.ALIGN_CENTER_VERTICAL
        )
        self.offset = wx.TextCtrl(page, value="0", size=(105, -1))
        self.offset.SetMaxLength(8)
        self.offset.SetToolTip("从 0 开始，最大 67108864 B")
        line.Add(self.offset, 0, wx.ALIGN_CENTER_VERTICAL | wx.LEFT, 6)
        line.Add(
            wx.StaticText(page, label="预览长度 (B)"),
            0,
            wx.ALIGN_CENTER_VERTICAL | wx.LEFT,
            14,
        )
        self.length = wx.SpinCtrl(
            page, min=1, max=wizard.LIMITS["preview_bytes"], initial=512
        )
        line.Add(self.length, 0, wx.ALIGN_CENTER_VERTICAL | wx.LEFT, 6)
        line.AddStretchSpacer()
        self.view = button(page, line, "预览所选", self.peek)
        self.more = button(page, line, "继续预览", self.peek)
        box.Add(line, 0, wx.EXPAND | wx.BOTTOM, 5)
        self.content = wx.TextCtrl(
            page, style=wx.TE_READONLY | wx.TE_MULTILINE, size=(-1, self.FromDIP(90))
        )
        box.Add(self.content, 0, wx.EXPAND)

    def make_summary(self):
        page, box = self.page()
        box.Add(wx.StaticText(page, label=wizard.NOTE), 0, wx.BOTTOM, 6)
        self.summary = wx.StaticText(page)
        box.Add(self.summary)
        self.items = table(
            page,
            box,
            [
                ("文件", 190),
                ("记录偏移 (B)", 114),
                ("大小 (B)", 85),
                ("源预检", 83),
                ("依据", 310),
                ("分配状态", 105),
                ("内容 SHA-256", 490),
            ],
        )
        box.Add(
            wx.StaticText(
                page,
                label="另存需单独选择已有的独立目录，重新预检并明确确认。每批最多 100 项、64 MiB，不覆盖已有文件。",
            )
        )

    def select_scenario(self, event=None):
        self.scenario = tuple(wizard.TITLES)[self.scenarios.GetSelection()]
        lost = self.scenario == "lost"
        self.description.SetLabelText(wizard.INTRO[self.scenario])
        self.volume.Enable(not lost)
        self.range_hint.SetLabelText(
            "下一步核对镜像内的起止位置及读取预算，不沿用已有分区。"
            if lost
            else "优先复用本窗口已核对的同一卷索引。其他卷只在内存中建立临时索引。"
        )
        self.update()

    def show_step(self, step):
        self.book.ChangeSelection(step)
        self.heading.SetLabelText(
            (
                "1 / 3    选择场景和范围",
                "2 / 3    预览并勾选文件",
                "3 / 3    核对只读清单",
            )[step]
        )
        scope = (
            "整份镜像"
            if step == 0
            else (
                f"未确认候选卷 · 起点 {self.disk.volume_start:,} B"
                if isinstance(self.disk, image.CandidateDisk)
                else f"分区 {self.part}"
                if self.part
                else "镜像卷"
            )
        )
        self.source.SetLabelText(
            f"{self.disk.name}    ·    {scope}    ·    {self.disk.sector} B / 扇区"
        )
        self.status.SetLabelText(
            (
                "选择场景后继续，或返回专业模式。",
                "双击记录预览，勾选后核对清单。更改筛选会清空勾选。",
                "未写入文件。可返回修改选择，或进入本机另存预检。",
            )[step]
        )
        self.update()
        self.Layout()

    def update(self, event=None):
        if not self.request and self.book.GetSelection() != 0:
            return
        step = self.book.GetSelection()
        idle = self.pending is None
        self.stop.Enable(not idle)
        self.book.Enable(idle)
        self.back.Enable(idle and step > 0)
        self.expert.Enable(idle)
        self.forward.Enable(idle)
        if step == 0:
            self.forward.SetLabel(
                "查找候选卷…" if self.scenario == "lost" else "查找文件"
            )
        elif step == 1:
            clean = (
                self.query.GetValue() == self.request.contains
                and self.all_files.Value == self.request.all_files
            )
            self.listing.Enable(clean)
            self.expert.Enable(idle and clean)
            self.view.Enable(clean and self.listing.GetFirstSelected() >= 0)
            self.more.Enable(clean and self.next_offset is not None)
            listing = self.result["listing"]
            self.prev_page.Enable(clean and self.request.skip > 0)
            self.next_page.Enable(clean and listing["next_skip"] is not None)
            self.clear.Enable(bool(self.checked))
            self.forward.Enable(idle and clean and bool(self.checked))
            self.forward.SetLabel("核对清单")
            self.count.SetLabelText(
                f"第 {self.request.skip // self.request.limit + 1} 页    匹配 {listing['matched']:,} 项    已勾选 {len(self.checked)} 项"
            )
            if not clean:
                self.status.SetLabelText("条件已更改，请点击筛选。")
        else:
            self.forward.SetLabel("选择另存目录…")
            self.forward.Enable(
                idle and bool(self.result["checklist"]["counts"]["ready"])
            )
        self.Layout()

    def advance(self, event=None):
        if self.pending or not self.forward.IsEnabled():
            return
        step = self.book.GetSelection()
        if step == 2:
            with ExportDialog(self, scan=self.scan) as dialog:
                dialog.ShowModal()
                if dialog.result and dialog.result["phase"] != "preflight":
                    counts = dialog.result["counts"]
                    self.status.SetLabelText(
                        f"另存结束。成功 {counts['success']} 项，跳过 {counts['skipped']} 项，"
                        f"失败 {counts['failed']} 项，未处理 {counts['not_processed']} 项。上表保留源预检结果。"
                    )
            return
        if step == 1:
            self.run(replace(self.request, entries=tuple(self.checked)))
            return
        frame = self.frame
        self.release()
        self.disk, self.part = frame.disk, None
        if self.scenario == "lost":
            with DiscoveryDialog(frame, parent=self) as dialog:
                self.discovery = dialog
                try:
                    if dialog.ShowModal() != wx.ID_OK or not dialog.selected:
                        return
                    self.disk = dialog.selected
                finally:
                    self.discovery = None
        else:
            if self.disk.parts:
                self.part = self.volume.GetSelection() + 1
            if (
                not frame.candidate
                and frame.directory_index
                and frame.directory_index.source["part"] == self.part
            ):
                self.scan = frame.directory_index
        self.query.ChangeValue("")
        self.all_files.SetValue(False)
        self.all_files.Show(self.scenario == "damaged")
        self.run(wizard.Request(self.scenario))

    def apply(self, event=None):
        if self.request and not self.pending:
            self.run(
                wizard.Request(
                    self.scenario,
                    contains=self.query.GetValue(),
                    all_files=self.all_files.Value,
                )
            )

    def turn(self, event):
        skip = (
            self.request.skip - self.request.limit
            if event.GetId() == self.prev_page.GetId()
            else self.result["listing"]["next_skip"]
        )
        if skip is not None and skip >= 0:
            self.run(replace(self.request, skip=skip))

    def selection(self, event=None):
        self.next_offset = None
        self.offset.ChangeValue("0")
        self.content.ChangeValue("选中一行后点击预览，或双击文件。预览不代表文件完整。")
        if not self.restoring:
            self.update()

    def peek(self, event=None):
        i = self.listing.GetFirstSelected()
        if 0 <= i < len(self.rows) and self.view.IsEnabled():
            try:
                start = (
                    self.next_offset
                    if event and event.GetId() == self.more.GetId()
                    else int(self.offset.GetValue())
                )
                request = replace(
                    self.request,
                    preview_offset=self.rows[i]["entry_offset"],
                    file_offset=start,
                    length=self.length.GetValue(),
                )
            except ValueError:
                self.status.SetLabelText(
                    "文件内偏移须为 0–67108864 的整数，预览长度须为 1–4096 B。"
                )
                return
            self.offset.ChangeValue(str(start))
            self.run(request)

    def mark(self, event):
        i = event.GetIndex()
        if self.restoring or not 0 <= i < len(self.rows):
            return
        row = self.rows[i]
        offset = row["entry_offset"]
        if self.listing.IsItemChecked(i):
            if (
                len(self.checked) >= wizard.LIMITS["items"]
                and offset not in self.checked
            ):
                self.listing.CheckItem(i, False)
                self.status.SetLabelText("每批最多勾选 100 个文件。")
                return
            self.checked[offset] = row["path"]
        else:
            self.checked.pop(offset, None)
        self.update()

    def clear_selection(self, event=None):
        self.checked.clear()
        for i in range(len(self.rows)):
            self.listing.CheckItem(i, False)
        self.update()

    def run(self, request):
        if self.pending:
            return
        stop = self.pending = Event()
        self.status.SetLabelText("正在核对镜像与记录…")
        self.update()
        scan, disk, part = self.scan, self.disk, self.part

        def update(label, n):
            if self and self.pending is stop and not stop.is_set():
                self.status.SetLabelText(f"{label}    {n:,}")

        def progress(label, n):
            wx.CallAfter(update, label, n)

        def work():
            current = scan or wizard.scan_directory(
                disk, part, cancel=stop, progress=progress
            )
            try:
                return current, wizard.guide(
                    disk, request, part, scan=current, cancel=stop, progress=progress
                )
            except BaseException:
                if not scan:
                    current.close()
                raise

        self.task = self.frame.pool.submit(work, resources(disk, self.frame.disks))
        self.task.add_done_callback(
            lambda task: wx.CallAfter(self.finish, task, request)
        )

    def finish(self, task, request):
        if not self:
            return
        stop = self.pending
        self.pending = None
        try:
            scan, result = task.result()
            if stop.is_set():
                if scan is not self.scan:
                    scan.close()
                raise CancelledError
            self.scan, self.result = scan, result
        except CancelledError:
            self.status.SetLabelText("已取消，本次结果已丢弃。")
        except Exception as exc:
            self.status.SetLabelText(f"未能完成。{exc}。请核对卷、镜像和筛选范围。")
            self.status.SetToolTip(str(exc))
        else:
            if request.entries:
                self.display_summary()
            elif request.preview_offset is not None:
                self.display_preview()
            else:
                self.display_files(request)
        self.update()
        if self.closing:
            self.EndModal(wx.ID_CANCEL)

    def display_files(self, request):
        if not self.request or (self.request.contains, self.request.all_files) != (
            request.contains,
            request.all_files,
        ):
            self.checked.clear()
        self.request = request
        listing = self.result["listing"]
        self.advice.ChangeValue(self.result["advice"] + "\n" + listing["note"])
        self.rows = listing["files"]
        self.restoring = True
        self.listing.Freeze()
        try:
            self.listing.DeleteAllItems()
            for i, r in enumerate(self.rows):
                cells(
                    self.listing,
                    i,
                    r["path"],
                    "删除" if r["deleted"] else "现存",
                    "未关联" if r["unlinked"] else "已关联",
                    r["size"],
                    r["entry_offset"],
                    search.time_label(r),
                )
                if r["entry_offset"] in self.checked:
                    self.listing.CheckItem(i, True)
            if self.rows:
                self.listing.Select(0)
        finally:
            self.listing.Thaw()
            self.restoring = False
        self.selection()
        self.show_step(1)

    def display_preview(self):
        r = self.result["preview"]
        self.next_offset = r.get("next_offset")
        if r["status"] == "blocked":
            self.content.ChangeValue("未显示内容。" + r["reason"])
            self.status.SetLabelText("无法预览，请查看原因。仍可核对源清单。")
            return
        else:
            self.content.ChangeValue(
                f"{r['note']}    文件内 {r['file_offset']:,} B    本页 {r['bytes_read']:,} B\n"
                + (r["text"] if r["text"] is not None else r["hex"])
            )
        self.status.SetLabelText(
            "预览已核对。可勾选文件生成清单，或切换专业模式查看详细证据。"
        )

    def display_summary(self):
        report = self.result["checklist"]
        self.items.DeleteAllItems()
        for i, r in enumerate(report["items"]):
            cells(
                self.items,
                i,
                self.checked[r["entry_offset"]],
                r["entry_offset"],
                "未知" if r["size"] is None else r["size"],
                "源可读" if r["status"] == "ready" else LABELS[r["status"]],
                r["reason"],
                r["allocation"] or "未知",
                r["sha256"] or "—",
            )
        c = report["counts"]
        self.summary.SetLabelText(
            f"源可读 {c['ready']} 项    共 {report['ready_bytes']:,} B    跳过 {c['skipped']} 项    失败 {c['failed']} 项"
        )
        self.show_step(2)

    def previous(self, event=None):
        if self.pending:
            return
        if self.book.GetSelection() == 2:
            self.show_step(1)
        else:
            self.release()
            self.checked.clear()
            self.request = self.result = None
            self.disk = self.frame.disk
            self.show_step(0)

    def professional(self, event=None):
        if not self.pending:
            self.EndModal(wx.ID_OK if self.request else wx.ID_CANCEL)

    def transfer(self):
        frame = self.frame
        frame.tabs.ChangeSelection(0)
        if self.scan is not frame.directory_index:
            frame.focus_part(self.part - 1 if self.part else -1)
            frame.directory_index = self.scan
            if isinstance(self.disk, image.CandidateDisk):
                frame.candidate = self.disk
                frame.tabs.SetPageText(1, "候选卷 · 只读")
        frame.export_entries = self.checked.copy()
        frame.query.ChangeValue(self.request.contains)
        frame.minimum.ChangeValue("")
        frame.deleted.SetValue(self.result["filters"]["deleted_only"])
        frame.tabs.ChangeSelection(1)
        frame.files(
            options=search.FileQuery(kind="file", group=self.result["filters"]["group"])
        )

    def release(self):
        if self.scan and self.scan is not self.frame.directory_index:
            self.scan.close()
        self.scan = None

    def cancel(self, event=None):
        if self.pending:
            self.pending.set()
            self.task.cancel()
            self.stop.Disable()
            self.status.SetLabelText("正在取消，等待后台读取结束…")

    def dismiss(self, event=None):
        if self.pending:
            self.closing = True
            self.cancel()
            if isinstance(event, wx.CloseEvent) and event.CanVeto():
                event.Veto()
        else:
            self.EndModal(wx.ID_CANCEL)

    def key(self, event):
        if event.GetKeyCode() == wx.WXK_ESCAPE:
            if self.pending:
                self.cancel()
            else:
                self.dismiss()
            return
        event.Skip()
