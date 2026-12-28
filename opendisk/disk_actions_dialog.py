"""Local single-operation previews for RAW images. Only Save submits a write."""

from concurrent.futures import CancelledError
from dataclasses import replace
from pathlib import Path
import re
from threading import Event, Lock

import wx

from . import compare, fat_format, gpt_batch_undo, gpt_edit, gpt_init, gpt_undo, partition_map as pm
from .gpt_edit_dialog import _kind, _name
from .gpt_repair_dialog import write_and_reload
from .gpt_snapshot_dialog import LABELS
from .jobs import resources
from .layout import size


SERVICES = {"undo": gpt_undo, "batch": gpt_batch_undo, "init": gpt_init, "format": fat_format}
REGIONS = {
    **LABELS,
    "mbr": "保护 MBR", "fat1": "第一份 FAT 表", "fat2": "第二份 FAT 表",
    "root": "根目录簇", "reserved": "其余保留扇区", "boot": "主引导扇区",
}
RECOVERY_STATES = {
    "original": "保存前内容", "planned": "符合保存计划", "same": "前后相同",
    "partial": "部分写入", "unknown": "内容不符", "unchecked": "未核验",
}
RECOVERY_GOALS = {
    "edit": "恢复新建或删除分区前的 GPT 分区表",
    "init": "恢复初始化前的全零镜像",
    "format": "恢复独立格式化前的原始字节（仅限 FAT32 覆盖区）",
}
TITLES = {
    "undo": "撤销已保存的 GPT 编辑",
    "batch": "统一备份核验与批量撤销",
    "recovery": "写入中断诊断与恢复",
    "init": "初始化 GPT",
    "format": "FAT32 快速格式化",
}
WARNINGS = {
    "undo": (
        "只使用自己在保存时独立保留的撤销凭据。请勿信任他人一并提供的快照和凭据。\n"
        "撤销会移除本批新建的分区，恢复原先删除的分区项。撤销前的快照不能用于一键重做。"
    ),
    "batch": (
        "撤销会整批恢复原分区表和格式化前的字节。保存后若新增文件或镜像内容改变，禁止撤销。\n"
        "请只使用自己单独保留的撤销凭据。请勿信任他人一并提供的备份和凭据。"
    ),
    "recovery": (
        "恢复会把受影响的区域还原到操作前。请先另存完整镜像，保留原备份的文件名。\n"
        "只有本机中断日志、原备份和镜像内容均核对通过，才能确认写入。"
    ),
    "init": "仅限全零的普通 RAW 镜像。将建立保护 MBR 和两份空 GPT，不创建分区或文件系统。",
    "format": (
        "所选分区内的所有文件都将丢失。撤销 GPT 编辑不能还原格式化。\n"
        "快速格式化不能安全擦除旧数据，请先另存完整镜像。"
    ),
}
INSTRUCTIONS = {
    "undo": "选择保存前快照并核对独立保留的撤销凭据，再预览分区差异。",
    "batch": (
        "选择 .odbak 统一备份。没有撤销凭据或使用旧版备份时，只能核验并预览。\n"
        "撤销前将读取整份镜像，核对期间可取消。"
    ),
    "recovery": (
        "分区编辑选 .odgpt，初始化或独立格式化选 .bak，含格式化的批次选 .odbak。\n"
        "请选择原操作使用的逻辑扇区大小。诊断将只读核对镜像与本机日志，可随时取消。"
    ),
    "init": "请选择 512 B 或 4096 B 逻辑扇区。预览将读取整份镜像，检查所有字节是否为零。",
    "format": "请核对分区槽号、范围及 GUID，再预览格式化操作。",
}


class DiskActionDialog(wx.Dialog):
    def __init__(self, frame, action, *, region=None, receipt=None):
        super().__init__(
            frame, title=TITLES[action], style=wx.DEFAULT_DIALOG_STYLE | wx.RESIZE_BORDER,
        )
        self.frame, self.disk, self.action = frame, frame.disk, action
        self.plan = self.result = self.task = None
        self.pending = self.writing = self.finished = self.confirming = False
        self.controls, self.parts = [], []
        self.commit_lock = Lock()
        self.stop, self.committing = Event(), Event()
        box = wx.BoxSizer(wx.VERTICAL)

        def add(item, weight=0):
            box.Add(item, weight, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.TOP, 10)

        def field(title, ctrl):
            line = wx.BoxSizer(wx.HORIZONTAL)
            line.Add(wx.StaticText(self, label=title, size=self.FromDIP((92, -1))),
                     0, wx.ALIGN_CENTER_VERTICAL)
            line.Add(ctrl, 1)
            ctrl.SetName(title)
            ctrl.Bind(wx.EVT_CHOICE if isinstance(ctrl, wx.Choice) else wx.EVT_TEXT, self.invalidate)
            self.controls.append(ctrl)
            add(line)
            return line

        def button(label, callback):
            ctrl = wx.Button(self, label=label)
            ctrl.Bind(wx.EVT_BUTTON, lambda event: callback())
            return ctrl

        target = wx.TextCtrl(self, value=f"{size(self.disk.size)}    {self.disk.path}", style=wx.TE_READONLY)
        target.SetName("目标镜像")
        add(target)
        warning = wx.StaticText(self, label=WARNINGS[action])
        warning.SetForegroundColour("#a13628")
        add(warning)
        if action in ("undo", "batch", "recovery"):
            batch = action != "undo"
            path, proof = receipt or ("", "")
            self.snapshot = wx.TextCtrl(self, value=str(path))
            if action == "recovery":
                self.snapshot.SetHint("选择本次操作生成的 .odgpt、.bak 或 .odbak 原始备份")
                line = field("操作前备份", self.snapshot)
            else:
                self.snapshot.SetHint("选择含格式化批次的 .odbak 备份" if batch else "选择编辑时保存的 .odgpt 快照")
                line = field("统一备份" if batch else "保存前快照", self.snapshot)
            choose = button("选择备份…" if batch else "选择快照…", self.choose)
            self.controls.append(choose)
            line.Add(choose, 0, wx.LEFT, 8)
            if action != "recovery":
                self.proof = wx.TextCtrl(self, value=proof)
                self.proof.SetHint("粘贴保存时另存的 64 位十六进制撤销凭据" + ("，留空仅预览" if batch else ""))
                field("撤销凭据", self.proof)
        if action in ("init", "recovery"):
            self.sector = wx.Choice(self, choices=["512 B", "4096 B"])
            self.sector.SetSelection(wx.NOT_FOUND)
            field("逻辑扇区", self.sector)
        elif action == "format":
            self.part = wx.Choice(self)
            self.label = wx.TextCtrl(self)
            self.label.SetHint("可空，最多 11 个英文字母、数字、下划线、短横线或内部空格，自动转大写")
            field("目标分区", self.part)
            field("FAT32 卷标", self.label)
            self.region = region or next(
                (r for r in pm.regions(self.disk) if r.index == frame.part_index), None,
            )

        self.heading = wx.StaticText(self, label="待执行操作    尚未写入")
        self.heading.SetFont(self.heading.GetFont().Bold())
        add(self.heading)
        self.queue = wx.ListCtrl(self, style=wx.LC_REPORT | wx.LC_SINGLE_SEL | wx.LC_HRULES)
        # A format or initialization always has one row. Leave space for the
        # exact write extents instead of showing a mostly empty list.
        self.queue.SetMinSize(self.FromDIP((-1, 62)))
        self.queue.SetName("操作清单")
        columns = (
            ("操作", 90), ("槽号", 54), ("名称 / 卷标", 122), ("类型", 90),
            ("起始 LBA", 98), ("结束 LBA", 98), ("磁盘或分区 GUID", 304),
        )
        if action == "recovery":
            self.queue.SetName("中断诊断与恢复范围")
            columns = (
                ("区域", 134), ("槽号", 54), ("当前内容", 128), ("恢复顺序", 90),
                ("起始 LBA", 110), ("结束 LBA", 110), ("起始字节", 156), ("长度 B", 130),
            )
        for i, (title, width) in enumerate(columns):
            self.queue.InsertColumn(i, title, width=self.FromDIP(width))
        add(self.queue, 3 if action == "recovery" else 1)
        self.details = wx.TextCtrl(self, style=wx.TE_READONLY | wx.TE_MULTILINE | wx.HSCROLL)
        self.details.SetName("写入范围和备份位置")
        add(self.details, 3 if action == "format" else 2)
        self.status = wx.TextCtrl(
            self, size=self.FromDIP((-1, 70)), style=wx.TE_READONLY | wx.TE_MULTILINE,
        )
        self.status.SetName("任务状态")
        add(self.status)
        line = wx.BoxSizer(wx.HORIZONTAL)
        preview_label = {"batch": "核验并预览恢复", "recovery": "诊断并预览恢复"}
        self.preview_btn = button(preview_label.get(action, "预览待执行操作"), self.preview)
        self.cancel_btn = button("取消核对", self.cancel)
        self.save_btn = button("保存更改…", self.save)
        self.close = wx.Button(self, wx.ID_CANCEL, "关闭")
        self.close.SetDefault()
        self.close.Bind(wx.EVT_BUTTON, self.dismiss)
        line.Add(self.preview_btn, 0, wx.RIGHT, 8)
        line.Add(self.cancel_btn)
        line.AddStretchSpacer()
        line.Add(self.save_btn, 0, wx.RIGHT, 8)
        line.Add(self.close)
        box.Add(line, 0, wx.EXPAND | wx.ALL, 10)
        self.SetSizer(box)
        self.Bind(wx.EVT_CLOSE, self.dismiss)
        self.Bind(wx.EVT_CHAR_HOOK, self.key)
        area = wx.Display(max(0, wx.Display.GetFromWindow(frame))).GetClientArea()
        width = min(self.FromDIP(1010), area.width - self.FromDIP(32))
        preferred = {"batch": 670, "recovery": 745}
        height = min(self.FromDIP(preferred.get(action, 590)), area.height - self.FromDIP(52))
        self.SetMinClientSize((min(width, self.FromDIP(715)), min(height, self.FromDIP(470))))
        self.SetClientSize((width, height))
        self.CentreOnParent()
        self.invalidate()
        if action == "format" and self.current():
            self.run("load")

    @property
    def has_draft(self):
        return bool(self.plan and not self.finished)

    def current(self):
        return (self.frame.disk is self.disk and not self.frame.candidate
                and compare.eligible(self.disk))

    def update(self):
        idle = not (self.pending or self.finished or self.confirming)
        for ctrl in self.controls:
            ctrl.Enable(idle)
        self.preview_btn.Enable(idle and self.current())
        self.save_btn.Enable(idle and self.current() and self.has_draft)
        self.cancel_btn.Enable(self.pending and not self.stop.is_set() and not self.committing.is_set())
        self.close.Enable(not self.confirming and not (self.pending and self.writing))

    def invalidate(self, event=None):
        if self.finished or self.writing:
            return
        self.plan = None
        if self.action == "batch":
            self.heading.SetLabelText("恢复预览    尚未核验")
        elif self.action == "recovery":
            self.heading.SetLabelText("写入中断诊断    尚未检查")
        self.queue.DeleteAllItems()
        self.details.ChangeValue("")
        self.status.ChangeValue(INSTRUCTIONS[self.action]
                                if self.current() else "目标已变化或不是普通 RAW 镜像，请重新选择。")
        self.update()

    def choose(self):
        if self.action == "recovery":
            title = "选择写入中断前生成的原始备份"
            wildcard = (
                "OpenDisk 恢复备份|*.odgpt;*.bak;*.odbak|"
                "GPT 分区编辑快照|*.odgpt|GPT 初始化或 FAT32 格式化备份|*.bak|"
                "含格式化批次的统一备份|*.odbak"
            )
        elif self.action == "batch":
            title, wildcard = "选择保存前统一备份", "OpenDisk 统一备份|*.odbak"
        else:
            title, wildcard = "选择 GPT 编辑保存前的快照", "OpenDisk GPT 快照|*.odgpt"
        with wx.FileDialog(
            self, title, wildcard=wildcard,
            style=wx.FD_OPEN | wx.FD_FILE_MUST_EXIST | wx.FD_NO_FOLLOW,
        ) as picker:
            if picker.ShowModal() == wx.ID_OK:
                self.snapshot.SetValue(picker.GetPath())

    def parameters(self):
        if self.action in ("undo", "batch", "recovery"):
            path = Path(self.snapshot.Value.strip())
            if self.action == "recovery":
                if not path.is_absolute() or path.suffix.lower() not in (".odgpt", ".bak", ".odbak"):
                    raise ValueError("请选择原操作生成的 .odgpt、.bak 或 .odbak 备份。")
            elif self.action == "batch":
                if not path.is_absolute() or path.suffix.lower() != ".odbak":
                    raise ValueError("请选择保存前的 .odbak 统一备份。")
            elif not path.is_absolute() or path.suffix.lower() != ".odgpt":
                raise ValueError("请选择保存前的 .odgpt 快照。")
            if self.action != "recovery":
                proof = self.proof.Value.strip()
                if (self.action == "undo" or proof) and not re.fullmatch("[0-9a-fA-F]{64}", proof):
                    raise ValueError("请粘贴 64 位十六进制撤销凭据。")
                return self.disk.sector, (path, proof.lower())
        if self.action in ("init", "recovery"):
            if self.sector.Selection not in (0, 1):
                raise ValueError("请按镜像的使用要求选择 512 B 或 4096 B 逻辑扇区。")
            return (512, 4096)[self.sector.Selection], (path,) if self.action == "recovery" else ()
        if not 0 <= self.part.Selection < len(self.parts):
            raise ValueError("请选择一个基本数据分区或 ESP。")
        row = self.parts[self.part.Selection]
        return self.disk.sector, (row["slot"], row["partition_guid"], self.label.Value)

    def preview(self):
        if self.pending or self.finished or self.confirming:
            return
        self.invalidate()
        if not self.current():
            return
        if self.action == "format" and not self.parts:
            self.run("load")
            return
        try:
            self.request = self.parameters()
        except ValueError as exc:
            self.status.ChangeValue(str(exc))
            return
        self.run("preview")

    def unchanged(self):
        try:
            return self.current() and self.request == self.parameters()
        except ValueError:
            return False

    def save(self):
        if not self.save_btn.IsEnabled() or not self.plan or self.pending or self.confirming:
            return
        plan = self.plan
        if not self.unchanged():
            self.invalidate()
            return
        operation = {
            "batch": "整批撤销并恢复原始字节",
            "recovery": RECOVERY_GOALS.get(plan.get("operation"), "恢复至本批首次保存前"),
        }
        operation = operation.get(self.action, TITLES[self.action])
        message = (
            f"目标镜像    {self.disk.path}\n{self.summary}\n"
            f"共写入 {plan['write_bytes']:,} B。保存前备份    {plan['backup_path']}\n\n"
            f"{WARNINGS[self.action]}\n将释放当前目录索引及勾选。\n\n"
            f"确认对该镜像执行“{operation}”并保存更改？"
        )
        self.confirming = True
        self.update()
        try:
            answer = wx.MessageBox(message, "保存更改", wx.YES_NO | wx.NO_DEFAULT | wx.ICON_WARNING, self)
        finally:
            self.confirming = False
            self.update()
        if self.plan is not plan or not self.unchanged():
            self.invalidate()
            self.status.ChangeValue("目标或操作参数已变化，请重新核对。")
            return
        if answer == wx.YES:
            self.run("save")

    def key(self, event):
        if event.GetKeyCode() == wx.WXK_ESCAPE:
            self.dismiss(event)
        else:
            event.Skip()

    def dismiss(self, event):
        if not self.confirming and not (self.pending and self.writing):
            if self.pending:
                self.cancel()
            if not self.has_draft or wx.MessageBox(
                "放弃待执行操作并关闭？镜像不会改变。", "放弃更改",
                wx.YES_NO | wx.NO_DEFAULT | wx.ICON_WARNING, self,
            ) == wx.YES:
                self.EndModal(wx.ID_CANCEL)
                return
        if isinstance(event, wx.CloseEvent) and event.CanVeto():
            event.Veto()

    def cancel(self):
        with self.commit_lock:
            if not self.pending or self.committing.is_set() or self.stop.is_set():
                return
            self.stop.set()
        self.cancel_btn.Disable()
        self.status.ChangeValue("正在取消核对…")
        self.task.cancel()

    def run(self, stage):
        self.pending = True
        self.writing = stage == "save"
        stop, committing = self.stop, self.committing = Event(), Event()
        disk, action = self.disk, self.action
        keys = resources(disk, self.frame.disks)
        if stage != "load":
            sector, args = self.request
            if action in ("init", "recovery"):
                # Keep the original identity and the user's unresolved path for the locked checks.
                disk = replace(self.disk, sector=sector)
                disk.selected_path = getattr(self.disk, "selected_path", self.disk.path)
            if action in ("undo", "batch", "recovery"):
                keys += (("image", args[0]),)
        if self.writing:
            token = self.plan["confirmation"]
            self.frame.release_index()
            self.frame.SetStatusText(TITLES[action], 1)
        self.update()
        self.status.ChangeValue("正在复核，请稍候…" if self.writing else "正在只读核对…")
        last = -1

        def show(message):
            if self and self.pending and self.stop is stop and not stop.is_set():
                self.status.ChangeValue(message)
                self.cancel_btn.Enable(not committing.is_set())

        def progress(done, total):
            nonlocal last
            percent = done * 100 // max(1, total)
            if percent != last:
                last = percent
                wx.CallAfter(show, f"正在核对镜像内容    {percent}%")

        def commit():
            with self.commit_lock:
                if stop.is_set():
                    raise CancelledError()
                committing.set()
            wx.CallAfter(show, "正在备份、写入并回读验证，请勿中断。")

        def work():
            if stage == "load":
                return gpt_edit.regions(gpt_edit.begin(disk, local=True).original)
            if action == "recovery":
                if args[0].suffix.lower() == ".odbak":
                    from . import gpt_recovery as service
                else:
                    from . import single_recovery as service
            else:
                service = SERVICES[action]
            if stage == "preview":
                return service.preflight(disk, *args, cancel=stop, progress=progress)
            return write_and_reload(disk, lambda: service.execute(
                disk, *args, token, cancel=stop, progress=progress, committing=commit,
            ))

        self.task = self.frame.pool.submit(work, keys)
        self.task.add_done_callback(lambda task: wx.CallAfter(self.completed, task, stage))

    def completed(self, task, stage):
        if not self or self.frame.closed or self.task is not task:
            return
        self.pending = False
        self.writing = False
        if stage == "save":
            self.frame.SetStatusText("OpenDisk   |   只读浏览", 1)
        try:
            result = task.result()
            if stage == "save":
                self.saved(*result)
            elif self.stop.is_set():
                raise CancelledError()
            elif not self.current() or (stage == "preview" and not self.unchanged()):
                self.status.ChangeValue("目标或操作参数已变化，请重新核对。")
            elif stage == "load":
                self.populate(result)
            elif self.action == "recovery":
                self.render_recovery(result)
                if result["status"] == "ready":
                    self.plan = result
            elif result["status"] == "ready":
                self.render(result)
                self.plan = result
            elif self.action == "batch" and result["status"] == "preview":
                self.render(result)
            else:
                self.status.ChangeValue(result["reason"])
        except CancelledError:
            self.status.ChangeValue("已取消核对，未写入镜像。")
        except Exception as exc:
            self.status.ChangeValue(f"操作未完成。{exc}")
        self.update()
        self.Layout()

    def saved(self, result, updated, error, warning):
        if (self.stop.is_set() and not self.committing.is_set() and not result
                and updated and updated.identity == self.disk.identity and self.current()):
            self.status.ChangeValue("已取消核对，未写入镜像。待执行操作已保留。")
            return
        self.result = result
        self.finished = True
        self.frame.refresh_repaired_image(self.disk, updated)
        if result:
            self.heading.SetLabelText("已执行操作    回读验证通过")
            note = "撤销前保存的故障快照不能用于一键重做。" if self.action == "undo" else ""
            if self.action == "batch":
                note = "已验证恢复结果。撤销前备份仅供故障处理，不能用于一键重做。"
            elif self.action == "recovery":
                note = result["reason"] + "请保留原备份和本次恢复前备份。"
            text = (f"{TITLES[self.action]}已完成。{note}\n保存前备份    {result['backup_path']}\n"
                    f"SHA-256    {result['backup_sha256']}")
        else:
            self.heading.SetLabelText("保存未完成    上方仅为原计划")
            text = error
        self.status.ChangeValue("\n".join(filter(None, (text, warning))))
        self.frame.report.ChangeValue(self.status.Value)

    def populate(self, rows):
        kinds = {gpt_edit.TYPES["basic"], gpt_edit.TYPES["esp"]}
        self.parts = [row for row in rows if row.get("type_guid") in kinds
                      and not row["attributes"] & (1 << 60)]
        self.part.Clear()
        chosen = wx.NOT_FOUND
        for i, row in enumerate(self.parts):
            self.part.Append(
                f'槽 {row["slot"]}    {_kind(row)}    {_name(row["name"])}    {size(row["length"])}'
                f'    LBA {row["first_lba"]}–{row["last_lba"]}    {row["partition_guid"]}'
            )
            if self.region and (self.region.start, self.region.end) == (row["start"], row["end"]):
                chosen = i
        self.part.SetSelection(chosen)
        message = INSTRUCTIONS["format"]
        if not self.parts:
            message = "当前镜像没有可选的非只读基本数据分区或 ESP。"
        elif chosen == wx.NOT_FOUND:
            message = "没有选中符合要求的分区。请选择非只读的基本数据分区或 ESP。"
        self.status.ChangeValue(message)

    def render_recovery(self, plan):
        ready = plan["status"] == "ready"
        labels = {
            "ready": "待执行恢复    尚未写入", "blocked": "诊断结果    禁止写入",
            "original": "诊断结果    已是保存前状态", "completed": "诊断结果    已完成保存",
        }
        operation = plan.get("operation")
        heading = labels.get(plan["status"], "诊断结果    仅供查看")
        if ready and operation:
            heading += "    " + RECOVERY_GOALS[operation]
        self.heading.SetLabelText(heading)
        sector = plan["sector"]
        writes = plan["writes"]
        order = {(w["offset"], w["length"]): i for i, w in enumerate(writes, 1)}
        for i, item in enumerate(plan["regions"]):
            start, length = item["offset"], item["length"]
            state = item["state"]
            row = (
                REGIONS.get(item["region"], item["region"]), item.get("slot") or "—",
                RECOVERY_STATES.get(state, "未核验"), order.get((start, length), "—"),
                start//sector, (start+length-1)//sector, f"{start:,}", f"{length:,}",
            )
            self.queue.InsertItem(i, row[0])
            for j, value in enumerate(row[1:], 1):
                self.queue.SetItem(i, j, str(value))
            if state in ("unknown", "partial"):
                self.queue.SetItemTextColour(i, "#a13628" if state == "unknown" else "#905400")
            elif state == "planned":
                self.queue.SetItemTextColour(i, "#165596")
        kinds = {"edit": "GPT 分区编辑", "init": "GPT 初始化", "format": "独立 FAT32 快速格式化"}
        source = {"save": "保存更改" if operation else "批量保存", "undo": "批量撤销", "recovery": "中断恢复"}
        verified = {True: "通过", False: "不符", None: "未核实"}
        self.summary = (
            f'逻辑扇区 {sector} B，恢复 {len(writes)} 个范围。\n'
            f'依据原备份    {plan["snapshot_path"]}'
        )
        kind = kinds[operation] if operation else f'备份版本 {plan["archive_version"]}'
        lines = [
            f'本机日志{"通过" if plan["journal_verified"] else "未核实"}    '
            f'操作    {source.get(plan["direction"], "未确定")}    '
            f'其他数据核对{verified[plan["payload_verified"]]}    逻辑扇区 {sector} B',
            f'{kind}    磁盘 GUID    {plan["disk_guid"] or "—"}',
            f'备份 SHA-256    {plan["snapshot_sha256"]}',
        ]
        if ready:
            lines.extend((
                f'恢复前另存备份    {plan["backup_path"]}',
                f'待写入范围    共 {len(writes)} 段，{plan["write_bytes"]:,} B',
            ))
            for i, item in enumerate(writes, 1):
                start, length = item["offset"], item["length"]
                name = REGIONS.get(item["region"], item["region"])
                slot = f'槽 {item["slot"]}    ' if item.get("slot") else ""
                lines.append(f"{i}.    {slot}{name}    字节 {start:,}–{start+length-1:,}    长度 {length:,} B")
        self.details.ChangeValue("\n".join(lines))
        tip = "核对恢复范围和备份位置后，点击“保存更改”并确认。" if ready else "只读诊断，不能保存更改。"
        self.status.ChangeValue(f'{plan["reason"]}\n{tip}')

    def render(self, plan):
        def row(op, slot, name, kind, first, last, guid):
            i = self.queue.InsertItem(self.queue.ItemCount, op)
            for col, value in enumerate((slot, name, kind, first, last, guid), 1):
                self.queue.SetItem(i, col, str(value))
            if op in ("删除", "快速格式化", "撤销格式化"):
                self.queue.SetItemTextColour(i, "#a13628")

        n = plan["sector"]
        preview_only = plan["status"] == "preview"
        if self.action in ("undo", "batch"):
            counts = []
            if self.action == "batch":
                self.heading.SetLabelText(
                    "恢复预览    仅供核对，不能保存" if preview_only else "待执行操作    尚未写入"
                )
                # Changes are sorted by GPT slot, but volumes are restored in reverse save order.
                formats = {c["slot"]: c["format"] for c in plan["changes"] if c["format"]}
                slots = dict.fromkeys(item["slot"] for item in plan["writes"] if "slot" in item)
                for slot in slots:
                    fmt = formats[slot]
                    row("撤销格式化", slot, fmt["label"] or "无卷标", "FAT32",
                        fmt["first_lba"], fmt["last_lba"], fmt["partition_guid"])
                counts.append(f"撤销 FAT32 快速格式化 {len(slots)} 项（槽号 {'、'.join(map(str, slots))}）")
            for key, op in (("current", "删除"), ("restore", "恢复")):
                count = 0
                for change in plan["changes"]:
                    part = change[key]
                    if part and change["current"] != change["restore"]:
                        row(op, change["slot"], _name(part["name"]), _kind(part),
                            part["first_lba"], part["last_lba"], part["partition_guid"])
                        count += 1
                counts.append(f"{op} {count} 个分区")
            source = "依据统一备份" if self.action == "batch" else "依据快照"
            self.summary = "，".join(counts) + f"。\n{source}    {self.request[1][0]}"
        elif self.action == "init":
            first, last = plan["usable_start"] // n, plan["usable_end"] // n - 1
            row("初始化", "—", "可用区域", "GPT", first, last, plan["disk_guid"])
            self.summary = f"初始化空 GPT，逻辑扇区 {n} B，可用范围 LBA {first}–{last}。"
        else:
            first, last = plan["start"] // n, (plan["start"] + plan["length"]) // n - 1
            label = plan["label"] or "无卷标"
            row("快速格式化", plan["slot"], label, "FAT32", first, last, plan["partition_guid"])
            self.summary = (
                f'槽 {plan["slot"]}    LBA {first}–{last}    {plan["partition_guid"]}\n'
                f'FAT32    卷标 {label}    簇大小 {plan["cluster_size"]:,} B\n'
                '仅备份分区开头将被覆盖的字节。'
            )
            if plan["kind"] == "esp":
                self.summary += "这是 EFI 系统分区，格式化后系统可能无法启动。"
        lines = [self.summary]
        if self.action == "batch":
            check_status = {True: "通过", False: "不符", None: "未核实"}
            checks = [
                name + check_status[plan[key]]
                for key, name in (("archive_verified", "备份校验"), ("proof_verified", "凭据"),
                                  ("payload_verified", "镜像内容"))
            ]
            lines.extend((
                f'备份版本 {plan["archive_version"]}    ' + "    ".join(checks),
                f'备份 SHA-256    {plan["snapshot_sha256"]}',
            ))
        if not preview_only:
            lines.append(f'保存前备份    {plan["backup_path"]}')
        lines.append(f'预计写入范围    共 {plan["write_bytes"]:,} B    逻辑扇区 {n} B')
        for item in plan["writes"]:
            start, length = item["offset"], item["length"]
            name = REGIONS.get(item["region"], item["region"])
            if "slot" in item:
                name = f'槽 {item["slot"]}    {name}'
            lines.append(f"{name}    字节 {start:,}–{start+length-1:,}    长度 {length:,} B")
        self.details.ChangeValue("\n".join(lines))
        tip = "仅预览，不能保存更改。" if preview_only else "请检查清单和写入范围，点击“保存更改”后还需确认。"
        self.status.ChangeValue(f'{plan["reason"]}\n{tip}')
