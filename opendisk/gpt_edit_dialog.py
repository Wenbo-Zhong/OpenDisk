"""Modal GPT workspace. Only the explicitly confirmed save job can write."""

from threading import Event, Lock

import wx

from . import gpt_edit as edit, partition_map as pm
from .gpt_repair_dialog import write_and_reload
from .jobs import resources
from .layout import size

FORMAT_WARNING = "快速格式化会使原文件无法访问。\n撤销需统一备份、独立凭据及保存后内容未变的镜像。"
ESP_WARNING = "格式化 EFI 系统分区可能导致系统无法启动。"
LABEL_HINT = "可空，最多 11 个英文字母、数字、内部空格或 _ -"
FORMAT_TYPES = {edit.TYPES["basic"], edit.TYPES["esp"]}


def _name(text):
    return "".join(c if c.isprintable() else " " for c in text) or "未命名"


def _kind(row):
    return pm.TYPES.get(row["type_guid"], row["type_guid"])


class _OperationDialog(wx.Dialog):
    operations = ()

    @property
    def operation(self):
        return self.operations[0] if self.operations else None

    def finish_form(self, box):
        buttons = self.CreateButtonSizer(wx.OK | wx.CANCEL)
        box.Add(buttons, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 12)
        add = self.FindWindowById(wx.ID_OK, self)
        add.SetLabel("加入待执行")
        self.FindWindowById(wx.ID_CANCEL, self).SetLabel("取消")
        add.Bind(wx.EVT_BUTTON, self.accept)
        self.SetSizerAndFit(box)
        self.CentreOnParent()

    def accept(self, event=None):
        try:
            ops = self.proposed()
            # Validate the entire prefix before returning any operation to the editor.
            self.Parent.propose(*ops)
        except ValueError as exc:
            wx.MessageBox(str(exc), "未加入待执行操作", wx.OK | wx.ICON_WARNING, self)
            return
        self.operations = ops
        self.EndModal(wx.ID_OK)


class CreateDialog(_OperationDialog):
    def __init__(self, parent, row, sector):
        super().__init__(parent, title="新建 GPT 分区")
        self.region, self.sector = row, sector
        box = wx.BoxSizer(wx.VERTICAL)
        start, end = row["start"], row["end"]
        self.aligned = (start + edit.MIB - 1) // edit.MIB * edit.MIB
        info = f"空闲空间  {size(end-start)}    LBA {start//sector:,} – {end//sector-1:,}"
        box.Add(wx.StaticText(self, label=info), 0, wx.ALL, 12)
        form = wx.FlexGridSizer(cols=2, vgap=9, hgap=12)
        form.AddGrowableCol(1)
        box.Add(form, 0, wx.EXPAND | wx.LEFT | wx.RIGHT, 12)

        def field(label, ctrl):
            form.Add(wx.StaticText(self, label=label), 0, wx.ALIGN_CENTER_VERTICAL)
            form.Add(ctrl, 1, wx.EXPAND)
            return ctrl

        self.kind = field("分区类型", wx.Choice(
            self, choices=[pm.TYPES[v] for v in edit.TYPES.values()]
        ))
        self.kind.SetSelection(0)
        self.name_field = field("分区名称", wx.TextCtrl(self, size=self.FromDIP((315, -1))))
        self.name_field.SetHint("可选，最多 36 个 UTF-16 代码单元")
        self.align = field("起点对齐", wx.Choice(self, choices=["1 MiB", f"逻辑扇区（{sector} B）"]))
        self.align.SetSelection(0 if self.aligned < end else 1)
        self.start = field("起始扇区 (LBA)", wx.TextCtrl(self))
        line = wx.BoxSizer(wx.HORIZONTAL)
        self.amount = wx.TextCtrl(self)
        self.unit = wx.Choice(self, choices=["MiB", "GiB", "扇区"])
        maximum = wx.Button(self, label="最大")
        line.Add(self.amount, 1, wx.RIGHT, 6)
        line.Add(self.unit, 0, wx.RIGHT, 6)
        line.Add(maximum)
        field("分区大小", line)
        self.format_check = field("文件系统", wx.CheckBox(self, label="同时加入 FAT32 快速格式化"))
        self.label = field("FAT32 卷标", wx.TextCtrl(self))
        self.label.SetHint("例如 DATA_01")
        self.label.SetName("FAT32 卷标")
        self.label_tip = wx.StaticText(self, label=LABEL_HINT + "，自动转大写。")
        box.Add(self.label_tip, 0, wx.RESERVE_SPACE_EVEN_IF_HIDDEN | wx.TOP | wx.LEFT | wx.RIGHT, 12)
        self.note = wx.StaticText(self, size=self.FromDIP((440, 64)), style=wx.ST_NO_AUTORESIZE)
        box.Add(self.note, 0, wx.ALL, 12)
        maximum.Bind(wx.EVT_BUTTON, self.maximum)
        self.align.Bind(wx.EVT_CHOICE, self.reset_start)
        self.format_check.Bind(wx.EVT_CHECKBOX, self.update_format)
        self.kind.Bind(wx.EVT_CHOICE, self.update_format)
        self.update_format()
        self.reset_start()
        self.finish_form(box)

    def update_format(self, event=None):
        selected = list(edit.TYPES.values())[self.kind.Selection]
        checked = self.format_check.IsChecked()
        # A change of type must not silently drop an already requested format.
        self.format_check.Enable(selected in FORMAT_TYPES or checked)
        self.label.Enable(checked and selected in FORMAT_TYPES)
        self.label_tip.Show(self.label.IsEnabled())
        if selected not in FORMAT_TYPES:
            message = "只有基本数据分区和 ESP 支持 FAT32 快速格式化。"
        elif checked:
            message = FORMAT_WARNING
            if selected == edit.TYPES["esp"]:
                message += "\n" + ESP_WARNING
        else:
            message = "默认只建立分区项，不格式化。空闲区可能仍有原始数据。"
        self.note.SetForegroundColour("#a13628" if checked else self.GetForegroundColour())
        self.note.SetLabelText(message)

    def reset_start(self, event=None):
        value = self.aligned if self.align.Selection == 0 else self.region["start"]
        self.start.ChangeValue(str(value // self.sector))
        self.maximum()

    def maximum(self, event=None):
        start = self.start.GetValue().strip()
        if not start.isdecimal() or len(start) > 20:
            return
        count = self.region["end"] - int(start) * self.sector
        if count > 0:
            self.unit.SetSelection(0 if count % edit.MIB == 0 else 2)
            self.amount.ChangeValue(str(count // (edit.MIB if self.unit.Selection == 0 else self.sector)))

    def proposed(self):
        values = [ctrl.GetValue().strip() for ctrl in (self.start, self.amount)]
        if not all(v.isdecimal() and len(v) <= 20 for v in values):
            raise ValueError("请输入十进制整数字符。")
        start = int(values[0]) * self.sector
        length = int(values[1]) * (edit.MIB, 1024*edit.MIB, self.sector)[self.unit.Selection]
        if not self.region["start"] <= start < start+length <= self.region["end"]:
            raise ValueError("请核对起点和大小，分区必须完整位于所选空闲区域。")
        op = dict(
            action="create", start=start, length=length, name=self.name_field.Value,
            kind=list(edit.TYPES)[self.kind.Selection],
            alignment="mib" if self.align.Selection == 0 else "sector",
        )
        if self.format_check.IsChecked():
            return op, dict(action="format", create_index=len(self.Parent.ops)+1, label=self.label.Value)
        return (op,)


class FormatDialog(_OperationDialog):
    def __init__(self, parent, row):
        super().__init__(parent, title="加入 FAT32 快速格式化")
        self.row = row
        box = wx.BoxSizer(wx.VERTICAL)
        target = wx.StaticText(self)
        target.SetLabelText(
            f'槽 {row["slot"]}    {_kind(row)}    {size(row["length"])}    '
            f'LBA {row["first_lba"]}–{row["last_lba"]}\n'
            f'分区 GUID    {row["partition_guid"]}'
        )
        box.Add(target, 0, wx.ALL, 12)
        box.Add(wx.StaticText(self, label="FAT32 卷标（自动转大写）"), 0, wx.LEFT, 12)
        self.label = wx.TextCtrl(self, size=self.FromDIP((410, -1)))
        self.label.SetHint(LABEL_HINT)
        self.label.SetName("FAT32 卷标")
        box.Add(self.label, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.TOP, 12)
        warning = FORMAT_WARNING
        if row["type_guid"] == edit.TYPES["esp"]:
            warning += "\n" + ESP_WARNING
        note = wx.StaticText(self, label=warning)
        note.SetForegroundColour("#a13628")
        box.Add(note, 0, wx.ALL, 12)
        self.finish_form(box)

    def proposed(self):
        row = self.row
        index = self.Parent.creation_index(row)
        op = dict(action="format", label=self.label.Value)
        if index is not None:
            op["create_index"] = index
        else:
            op.update(slot=row["slot"], partition_guid=row["partition_guid"])
        return (op,)


class EditDialog(wx.Dialog):
    def __init__(self, frame, region=None):
        super().__init__(frame, title="编辑 GPT 分区", style=wx.DEFAULT_DIALOG_STYLE | wx.RESIZE_BORDER)
        self.frame = frame
        self.disk = frame.disk
        self.region = region
        self.session = self.plan = self.result = None
        self.ops, self.rows = [], []
        self.formats = {}
        self.pending = True
        self.confirming = False
        self.finished = False
        self.committing = Event()
        self.stop = Event()
        self.commit_lock = Lock()
        box = wx.BoxSizer(wx.VERTICAL)
        self.SetSizer(box)

        def add(item, weight=0):
            box.Add(item, weight, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.TOP, 10)

        def button(line, label, callback):
            ctrl = wx.Button(self, label=label)
            ctrl.Bind(wx.EVT_BUTTON, lambda event: callback())
            line.Add(ctrl, 0, wx.RIGHT, 6)
            return ctrl

        def listing(columns):
            ctrl = wx.ListCtrl(self, style=wx.LC_REPORT | wx.LC_SINGLE_SEL | wx.LC_HRULES)
            for index, (label, width) in enumerate(columns):
                ctrl.InsertColumn(index, label, width=self.FromDIP(width))
            add(ctrl, 1)
            return ctrl

        add(wx.TextCtrl(self, value=f"{self.disk.sector} B/扇区    {self.disk.path}", style=wx.TE_READONLY))
        self.heading = wx.StaticText(self, label="预计布局    蓝色为原分区，绿色为新建分区，灰色为空闲空间")
        self.heading.SetFont(self.heading.GetFont().Bold())
        add(self.heading)
        self.strip = wx.Panel(self, size=self.FromDIP((-1, 38)))
        self.strip.SetBackgroundStyle(wx.BG_STYLE_PAINT)
        self.strip.Bind(wx.EVT_PAINT, self.paint)
        self.strip.Bind(wx.EVT_LEFT_DOWN, self.pick)
        add(self.strip)
        self.listing = listing([
            ("区域 / 名称", 140), ("槽号", 50), ("分区类型", 90), ("大小", 95),
            ("预计 FAT32 卷标", 130), ("起始 LBA", 102), ("结束 LBA", 102), ("分区 GUID", 302),
        ])
        self.listing.SetName("预计分区布局")
        self.listing.Bind(wx.EVT_LIST_ITEM_SELECTED, self.update)
        self.listing.Bind(wx.EVT_LIST_ITEM_DESELECTED, self.update)
        controls = wx.BoxSizer(wx.HORIZONTAL)
        self.add_btn = button(controls, "新建分区…", self.create)
        self.del_btn = button(controls, "删除分区", self.delete)
        self.format_btn = button(controls, "FAT32 快速格式化…", self.format_partition)
        self.format_btn.SetToolTip("对新建或已有的可写基本数据分区、ESP 排入快速格式化，保存更改时才写入")
        controls.AddStretchSpacer()
        self.undo_btn = button(controls, "撤销上一步", self.undo)
        self.clear_btn = button(controls, "清空待执行", self.clear)
        add(controls)
        self.caption = wx.StaticText(self, label="待执行操作（0）")
        self.caption.SetFont(self.caption.GetFont().Bold())
        add(self.caption)
        self.queue = listing([
            ("顺序", 46), ("操作", 90), ("槽号", 46), ("分区名称", 100), ("类型", 80),
            ("FAT32 卷标", 112), ("起始 LBA", 98), ("结束 LBA", 98), ("分区长度 B", 110),
            ("格式化写入 B", 105), ("分区 GUID", 314),
        ])
        self.queue.SetName("待执行操作")
        self.status = wx.TextCtrl(
            self, size=self.FromDIP((-1, 93)), style=wx.TE_MULTILINE | wx.TE_READONLY
        )
        add(self.status)
        bottom = wx.BoxSizer(wx.HORIZONTAL)
        self.cancel_btn = button(bottom, "取消核对", self.cancel)
        bottom.AddStretchSpacer()
        self.save_btn = button(bottom, "保存更改…", self.save)
        self.close = wx.Button(self, wx.ID_CANCEL, "关闭")
        self.close.Bind(wx.EVT_BUTTON, self.dismiss)
        self.close.SetDefault()
        bottom.Add(self.close)
        box.Add(bottom, 0, wx.EXPAND | wx.ALL, 10)
        self.Bind(wx.EVT_CLOSE, self.dismiss)
        self.Bind(wx.EVT_CHAR_HOOK, self.key)
        display = wx.Display(max(0, wx.Display.GetFromWindow(frame)))
        area = display.GetClientArea()
        width = min(self.FromDIP(1280), area.width - self.FromDIP(32))
        height = min(self.FromDIP(590), area.height - self.FromDIP(52))
        self.SetMinClientSize((min(width, self.FromDIP(745)), min(height, self.FromDIP(474))))
        self.SetClientSize((width, height))
        self.CentreOnParent()
        self.status.ChangeValue("正在核对主备 GPT 和镜像身份…")
        self.update()
        self.run(lambda: edit.begin(self.disk, local=True), self.loaded)

    @property
    def has_draft(self):
        return bool(self.ops and not self.finished)

    def run(self, work, done):
        task = self.task = self.frame.pool.submit(work, resources(self.disk, self.frame.disks))
        task.add_done_callback(lambda f: wx.CallAfter(done, f))

    def loaded(self, task):
        if not self or self.frame.closed or self.task is not task:
            return
        self.pending = False
        try:
            self.session = task.result()
        except Exception as exc:
            self.status.ChangeValue(f"不可编辑。{exc}")
            self.update()
            return
        if self.frame.disk is not self.disk or self.frame.candidate:
            self.session = None
            self.status.ChangeValue("当前选择已变化，请关闭并重新打开。")
            self.update()
            return
        gap = self.frame.gap
        part = self.frame.part_index
        start = gap.start if gap else self.disk.parts[part].offset if part >= 0 else None
        r = self.region
        self.render([], r.start if r else start)
        if r and self.IsModal():
            selected = self.selected()
            if not selected or (selected["start"], selected["end"]) != (r.start, r.end):
                self.status.ChangeValue("所选区域已变化，请重新选择。")
            elif r.index is None and selected["slot"] is None:
                self.create()
            elif r.index is not None and selected["slot"] is not None:
                self.delete()

    def selected(self):
        index = self.listing.GetFirstSelected()
        return self.rows[index] if 0 <= index < len(self.rows) else None

    def update(self, event=None):
        active = bool(self.session and not self.pending and not self.finished and not self.confirming)
        row = self.selected()
        can_add = active and len(self.ops) < edit.MAX_OPERATIONS
        available = bool(can_add and row and row["slot"] is not None
                         and row["partition_guid"] not in self.formats)
        self.add_btn.Enable(bool(can_add and row and row["slot"] is None))
        self.del_btn.Enable(available)
        self.format_btn.Enable(available and row["type_guid"] in FORMAT_TYPES
                               and not row["attributes"] & (1 << 60))
        self.undo_btn.Enable(active and bool(self.ops))
        self.clear_btn.Enable(active and bool(self.ops))
        self.save_btn.Enable(bool(active and self.plan and self.plan.changed))
        self.close.Enable(not self.confirming and (not self.pending or self.session is None))
        self.cancel_btn.Enable(self.pending and self.session is not None
                               and not self.committing.is_set() and not self.stop.is_set())
        self.strip.Refresh()

    def boxes(self):
        items = [
            pm.Region(i if r["slot"] else None, r["start"], r["end"])
            for i, r in enumerate(self.rows)
        ]
        return pm.geometry(items, self.strip.GetClientSize().width)

    def paint(self, event):
        dc = wx.AutoBufferedPaintDC(self.strip)
        dc.SetBackground(wx.Brush("#f1f3f5"))
        dc.Clear()
        height = self.strip.GetClientSize().height
        selected = self.selected()
        for region, x, end in self.boxes():
            row = next(r for r in self.rows if r["start"] == region.start)
            free = row["slot"] is None
            color = "#e4e8ed" if free else "#197952" if self.creation_index(row) else "#37608c"
            dc.SetBrush(wx.Brush(color))
            dc.SetPen(wx.Pen("#dd8800", 3) if row is selected else wx.WHITE_PEN)
            dc.DrawRectangle(x, 0, end-x, height)
            label = ("空闲" if free else f'#{row["slot"]}') + "  " + size(row["length"])
            if row.get("partition_guid") in self.formats:
                label += "  FAT32"
            w, h = dc.GetTextExtent(label)
            if end-x > w+10:
                dc.SetTextForeground("#35414c" if free else "#ffffff")
                dc.DrawText(label, (x+end-w)//2, (height-h)//2)

    def pick(self, event):
        for region, x, end in self.boxes():
            if x <= event.GetX() < end:
                self.mark(next(i for i, r in enumerate(self.rows) if r["start"] == region.start))
                return

    def mark(self, i):
        self.listing.Select(i)
        self.listing.EnsureVisible(i)
        self.update()

    def creation_index(self, row):
        # References count every prior operation, including deletes and formats.
        return next((i for i, op in enumerate(self.plan.queue, 1)
                     if op["action"] == "create" and op["partition_guid"] == row["partition_guid"]), None)

    def render(self, ops, focus=None):
        plan = self.session.plan(ops)
        self.ops, self.plan = ops, plan
        self.formats = {op["partition_guid"]: op for op in plan.queue if op["action"] == "format"}
        self.listing.DeleteAllItems()
        self.queue.DeleteAllItems()
        self.rows = edit.regions(plan.layout)
        n = self.disk.sector
        for i, row in enumerate(self.rows):
            free = row["slot"] is None
            new = not free and self.creation_index(row) is not None
            fmt = self.formats.get(row.get("partition_guid"))
            label = "空闲空间" if free else ("[新建] " if new else "") + _name(row["name"])
            self.listing.InsertItem(i, label)
            values = [
                str(row["slot"] or "—"), "—" if free else _kind(row), size(row["length"]),
                (fmt["label"] or "无卷标") if fmt else "—",
                str(row["start"]//n), str(row["end"]//n-1), row.get("partition_guid", ""),
            ]
            for j, value in enumerate(values, 1):
                self.listing.SetItem(i, j, value)
            if new or free:
                self.listing.SetItemTextColour(i, "#197952" if new else "#586776")
        for i, op in enumerate(plan.queue):
            self.queue.InsertItem(i, str(i+1))
            action = op["action"]
            formatting = action == "format"
            values = [
                {"create": "新建", "delete": "删除", "format": "快速格式化"}[action],
                str(op["slot"]), _name(op["name"]), _kind(op),
                (op["label"] or "无卷标") if formatting else "—",
                str(op["first_lba"]), str(op["last_lba"]), str(op["length"]),
                str(op["write_bytes"]) if formatting else "—", op["partition_guid"],
            ]
            for j, value in enumerate(values, 1):
                self.queue.SetItem(i, j, value)
            self.queue.SetItemTextColour(i, "#197952" if action == "create" else "#a13628")
            self.queue.EnsureVisible(i)
        self.caption.SetLabelText(f"待执行操作（{len(ops)}）    尚未写入")
        if plan.formats:
            message = (
                f"将快速格式化 {len(plan.formats)} 个分区，整批共写入 {plan.report()['write_bytes']:,} B。"
                "请核对槽号、卷标和范围。\n"
                f"{self.format_warning()}\n若需删除或重新格式化，请先撤销对应的格式化操作。"
            )
        elif plan.changed:
            message = ("只修改 GPT 分区表，不格式化、不擦除区域数据。删除后原文件可能无法访问。\n"
                       "请检查上方操作，点击“保存更改”后核对并确认。")
        else:
            message = "尚无更改。选择空闲空间新建分区，或选择分区加入删除、FAT32 快速格式化操作。"
        self.status.ChangeValue(message)
        # The first gap often only contains alignment padding before LBA 2048.
        default = max(
            (i for i, r in enumerate(self.rows) if r["slot"] is None),
            key=lambda i: self.rows[i]["length"], default=0,
        )
        self.mark(next((i for i, r in enumerate(self.rows)
                        if focus is not None and r["start"] <= focus < r["end"]), default))

    def format_warning(self):
        warning = FORMAT_WARNING.replace("\n", "")
        if any(op["type_guid"] == edit.TYPES["esp"] for op in self.formats.values()):
            warning += ESP_WARNING
        return warning

    def propose(self, *ops):
        return self.session.plan([*self.ops, *ops])

    def append_dialog(self, dialog, focus):
        plan = self.plan
        with dialog:
            if dialog.ShowModal() != wx.ID_OK or not dialog.operations:
                return
            if (self.pending or self.finished or self.plan is not plan
                    or self.frame.disk is not self.disk or self.frame.candidate):
                self.status.ChangeValue("当前选择或计划已变化，请重新核对。")
                return
            if focus is None:
                focus = dialog.operation["start"]
            self.render([*self.ops, *dialog.operations], focus)

    def create(self):
        if not self.add_btn.IsEnabled():
            return
        row = self.selected()
        self.append_dialog(CreateDialog(self, row, self.disk.sector), None)

    def format_partition(self):
        if self.format_btn.IsEnabled():
            row = self.selected()
            self.append_dialog(FormatDialog(self, row), row["start"])

    def delete(self):
        if self.del_btn.IsEnabled():
            row = self.selected()
            op = dict(action="delete", slot=row["slot"], partition_guid=row["partition_guid"])
            self.render([*self.ops, op], row["start"])

    def undo(self):
        if self.undo_btn.IsEnabled():
            self.render(self.ops[:-1], self.plan.queue[-1]["start"])

    def clear(self):
        if self.clear_btn.IsEnabled():
            self.render([])

    def key(self, event):
        if event.GetKeyCode() == wx.WXK_ESCAPE:
            self.dismiss(event)
        else:
            event.Skip()

    def dismiss(self, event):
        if self.pending and self.session is None:
            task, self.task = self.task, None
            task.cancel()
            self.EndModal(wx.ID_CANCEL)
            return
        if not self.pending and not self.confirming and (not self.has_draft or wx.MessageBox(
            "放弃全部待执行操作并关闭？镜像不会改变。", "放弃更改",
            wx.YES_NO | wx.NO_DEFAULT | wx.ICON_WARNING, self,
        ) == wx.YES):
            self.EndModal(wx.ID_CANCEL)
        elif isinstance(event, wx.CloseEvent) and event.CanVeto():
            event.Veto()

    def cancel(self):
        with self.commit_lock:
            if not self.cancel_btn.IsEnabled() or self.committing.is_set():
                return
            self.stop.set()
        self.cancel_btn.Disable()
        self.status.ChangeValue("正在取消核对…")
        self.task.cancel()

    def save_message(self):
        disk, plan = self.disk, self.plan
        creating = sum(item["action"] == "create" for item in plan.queue)
        deleting = sum(item["action"] == "delete" for item in plan.queue)
        if plan.formats:
            targets = []
            for op in self.formats.values():
                target = f'槽 {op["slot"]}（{op["label"] or "无卷标"}）'
                if len(plan.formats) <= 4:
                    target += f' LBA {op["first_lba"]}–{op["last_lba"]}'
                targets.append(target)
            formats = f"FAT32 快速格式化 {len(targets)} 项。\n" + "、".join(targets) + "\n"
            warning = self.format_warning() + "\n保存时需读取整份镜像。备份仅含相关元数据，请另存完整镜像。"
            backup = "保存前统一备份"
        else:
            formats = ""
            warning = "撤销需保存前快照、撤销凭据和未改变的镜像内容。请保留完整副本。"
            backup = "保存前快照"
        return (
            f"目标镜像    {disk.path}\n\n"
            f"新建 {creating} 项，删除 {deleting} 项。{formats}"
            f"共写入 {plan.report()['write_bytes']:,} B，随后回读验证。\n"
            f"{backup}    {plan.backup_path(disk)}\n\n"
            "将释放当前目录索引与勾选。删除分区可能使文件无法访问。\n"
            f"{warning}\n\n"
            "确认将全部待执行操作写入此镜像？"
        )

    def save(self):
        if not self.save_btn.IsEnabled() or not self.plan or self.pending or self.confirming:
            return
        disk, plan = self.disk, self.plan
        operations = tuple(dict(item) for item in self.ops)
        self.confirming = True
        self.update()
        try:
            answer = wx.MessageBox(self.save_message(), "保存更改",
                                   wx.YES_NO | wx.NO_DEFAULT | wx.ICON_WARNING, self)
        finally:
            self.confirming = False
            self.update()
        if answer != wx.YES:
            return
        if (self.pending or self.frame.disk is not disk or self.frame.candidate
                or self.plan is not plan or tuple(self.ops) != operations):
            self.status.ChangeValue("当前选择或计划已变化，请关闭并重新核对。")
            return
        self.pending = True
        self.frame.release_index()
        self.frame.SetStatusText("保存分区更改", 1)
        self.update()
        self.status.ChangeValue("正在复核镜像与待执行操作…")
        checking = "核对整份镜像和备份内容" if plan.formats else "核对镜像内容"
        stop = self.stop
        last = -1

        def show(message):
            if self and self.pending and self.stop is stop and not stop.is_set():
                self.status.ChangeValue(message)
                self.cancel_btn.Enable(not self.committing.is_set())

        def progress(done, total):
            nonlocal last
            percent = done*100//max(1, total)
            if percent != last:
                last = percent
                wx.CallAfter(show, f"{checking}    {percent}%")

        def committing():
            with self.commit_lock:
                if stop.is_set():
                    return
                self.committing.set()
            wx.CallAfter(show, "正在备份、保存并回读验证，请勿中断。")

        def work():
            return write_and_reload(disk, lambda: edit.save(
                disk, operations, plan.confirmation(disk), cancel=stop,
                progress=progress, committing=committing,
            ))

        self.run(work, self.completed)

    def completed(self, task):
        if not self or self.frame.closed or task is not self.task:
            return
        self.pending = False
        self.frame.SetStatusText("OpenDisk   |   只读浏览", 1)
        if task.cancelled():
            self.stop = Event()
            self.status.ChangeValue("已取消排队，未写入镜像。待执行操作已保留。")
            self.update()
            return
        try:
            self.result, updated, error, warning = task.result()
        except Exception as exc:
            updated, error, warning = None, str(exc), ""
        if (self.stop.is_set() and not self.committing.is_set() and not self.result
                and updated and updated.identity == self.disk.identity
                and self.frame.disk is self.disk and not self.frame.candidate):
            # The save barrier was never crossed. A retry still has to pass
            # the locked identity, metadata and ordered-plan checks.
            self.stop = Event()
            self.status.ChangeValue(f"{error}\n待执行操作已保留，可调整后重新保存。")
            self.update()
            return
        self.finished = True
        self.frame.refresh_repaired_image(self.disk, updated)
        if self.result:
            self.caption.SetLabelText(f"已执行操作（{len(self.ops)}）    回读验证通过")
            key = self.disk.identity[:2]
            if self.plan.formats:
                self.frame.undo_receipts.pop(key, None)
                self.frame.batch_receipts[key] = self.result["backup_path"], self.result["undo_proof"]
                text = (
                    f'已验证主备 GPT 和 {self.result["formatted"]} 个 FAT32 分区。'
                    '可在「分区 → 统一备份核验与批量撤销」核对。请单独保留以下凭据。\n'
                    f'撤销凭据    {self.result["undo_proof"]}\n'
                    f'保存前统一备份    {self.result["backup_path"]}\n'
                )
            else:
                self.frame.batch_receipts.pop(key, None)
                self.frame.undo_receipts[key] = self.result["backup_path"], self.result["undo_proof"]
                text = (
                    '已验证主备 GPT。可在「分区 → 撤销已保存的 GPT 编辑」核对。请单独保留以下凭据。\n'
                    f'撤销凭据    {self.result["undo_proof"]}\n'
                    f'保存前快照    {self.result["backup_path"]}\n'
                )
            text += f'SHA-256    {self.result["backup_sha256"]}'
        else:
            self.caption.SetLabelText("保存未完成    上方仅为原计划")
            text = error
        self.status.ChangeValue("\n".join(filter(None, (text, warning))))
        self.frame.report.ChangeValue(self.status.Value)
        self.update()
        self.Layout()
