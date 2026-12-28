"""Local, explicit snapshot creation and restoration of the original RAW image."""

from concurrent.futures import CancelledError
from pathlib import Path
from threading import Event

import wx

from . import gpt_snapshot as gps
from .gpt_repair_dialog import write_and_reload
from .jobs import resources

LABELS = {
    "mbr": "首扇区", "primary_header": "主表头", "primary_array": "主分区项",
    "backup_header": "备份表头", "backup_array": "备份分区项",
}
SIDES = {"primary": "主表", "backup": "备份表"}


def describe(report):
    lines = [
        f'快照    {report["snapshot_path"]}',
        f'容量 {report["size"]:,} B    逻辑扇区 {report["sector"]} B    分区数 {report["partitions"]}',
        f'快照磁盘 GUID    {report["disk_guid"]}',
    ]
    if report["status"] == "saved":
        return "\n".join(lines + [
            "", "请复制以下 SHA-256 并独立保存。主备表都损坏时还原需要这份记录。",
            report["snapshot_sha256"], "", "快照只包含分区表元数据。请另行保留完整镜像。",
        ])
    lines.extend(["", report["reason"], ""])
    if report["writes"]:
        lines.append(f'还原前备份    {report["backup_path"]}')
        lines.append(f'写入范围共 {report["write_bytes"]:,} B，只涉及下列区域')
        for item in report["writes"]:
            lines.append(f'{LABELS[item["region"]]}    {item["offset"]:,} + {item["length"]:,}')
        lines.append("")
    for key, status in report["current_copies"].items():
        reason = status["error"] or "结构校验通过"
        lines.append(f'当前{SIDES[key]}  {status["disk_guid"]}    {reason}')
    lines.append("\n还原前差异    起点与长度均为字节")
    for item in report["regions"]:
        fields = "、".join(item.get("fields", ()))
        lines.append(
            f'{LABELS[item["region"]]}    {item["offset"]:,} + {item["length"]:,}'
            f'    不同 {item["changed_bytes"]:,} B    {fields}'
        )
    for entry in report["entries"]:
        lines.append(
            f'{SIDES[entry["side"]]} 第 {entry["slot"]} 项    ' + "、".join(entry["fields"])
        )
        for key, label in (("current", "当前"), ("saved", "快照")):
            part = entry[key]
            detail = (
                f'{part["partition_guid"]}    LBA {part["first_lba"]}–{part["last_lba"]}'
                if part else "空项"
            )
            lines.append(f"    {label}    {detail}")
    return "\n".join(lines)


class SnapshotDialog(wx.Dialog):
    def __init__(self, frame):
        super().__init__(
            frame, title="GPT 备份与还原 · 普通 RAW 镜像",
            style=wx.DEFAULT_DIALOG_STYLE | wx.RESIZE_BORDER,
        )
        self.frame = frame
        self.disk = frame.disk
        self.pending = self.writing = self.finished = False
        self.result = self.plan = self.snapshot = None
        box = wx.BoxSizer(wx.VERTICAL)

        def add(item, proportion=0):
            box.Add(item, proportion, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.TOP, 10)

        self.status = wx.StaticText(self, label="请选择新建健康快照，或打开原镜像的快照进行只读核对。")
        self.status.SetFont(self.status.GetFont().Bold())
        add(self.status)
        add(wx.TextCtrl(self, value=str(self.disk.path), style=wx.TE_READONLY))
        add(wx.StaticText(self, label=(
            "只支持同一文件和标准 GPT。保存和还原核对需读取整份镜像。首扇区只核对，不写回。\n"
            "无完整 GPT 副本时，须填入备份时独立保存的 SHA-256。请勿使用待核对文件现算的摘要。"
        )))
        line = wx.BoxSizer(wx.HORIZONTAL)
        line.Add(wx.StaticText(self, label="备份时的 SHA-256  "), 0, wx.ALIGN_CENTER_VERTICAL)
        self.digest = wx.TextCtrl(self)
        self.digest.SetHint("有完整的匹配副本时可留空")
        self.digest.Bind(wx.EVT_TEXT, self.invalidate)
        line.Add(self.digest, 1)
        add(line)

        def button(label, function):
            b = wx.Button(self, label=label)
            b.Bind(wx.EVT_BUTTON, lambda e: function())
            return b

        actions = wx.BoxSizer(wx.HORIZONTAL)
        self.save = button("新建快照…", lambda: self.choose(True))
        self.load = button("打开快照并比较…", lambda: self.choose(False))
        self.check = button("重新核对", lambda: self.start("review", self.snapshot))
        self.stop = button("取消任务", self.cancel)
        for b in (self.save, self.load, self.check):
            actions.Add(b, 0, wx.RIGHT, 8)
        actions.AddStretchSpacer()
        actions.Add(self.stop)
        add(actions)
        self.details = wx.TextCtrl(
            self, size=self.FromDIP((715, 260)), style=wx.TE_READONLY | wx.TE_MULTILINE | wx.HSCROLL
        )
        add(self.details, 1)
        self.consent = wx.CheckBox(self, label="已核对目标和写入范围，确认修改该镜像的 GPT 并释放当前目录索引和勾选")
        self.consent.Bind(wx.EVT_CHECKBOX, self.update)
        add(self.consent)
        footer = wx.BoxSizer(wx.HORIZONTAL)
        footer.AddStretchSpacer()
        self.commit = button("备份当前状态并还原", self.submit)
        footer.Add(self.commit, 0, wx.RIGHT, 8)
        self.close = wx.Button(self, wx.ID_CANCEL, "关闭")
        self.close.SetDefault()
        self.close.Bind(wx.EVT_BUTTON, self.dismiss)
        footer.Add(self.close)
        box.Add(footer, 0, wx.EXPAND | wx.ALL, 10)
        self.Bind(wx.EVT_CLOSE, self.dismiss)
        self.Bind(wx.EVT_CHAR_HOOK, self.key)
        self.SetSizerAndFit(box)
        self.SetMinSize(self.GetSize())
        self.CentreOnParent()
        self.update()

    def key(self, event):
        if event.GetKeyCode() != wx.WXK_ESCAPE or not self.pending:
            event.Skip()

    def dismiss(self, event):
        if not self.pending:
            self.EndModal(wx.ID_CANCEL)
        elif isinstance(event, wx.CloseEvent) and event.CanVeto():
            event.Veto()

    def update(self, event=None):
        idle = not self.pending and not self.finished
        self.digest.Enable(idle)
        self.save.Enable(idle)
        self.load.Enable(idle)
        self.check.Enable(idle and bool(self.snapshot))
        self.stop.Enable(self.pending and not self.committing.is_set())
        self.consent.Enable(idle and bool(self.plan))
        self.commit.Enable(self.consent.IsEnabled() and self.consent.IsChecked())
        self.close.Enable(not self.pending)

    def invalidate(self, event=None):
        self.plan = None
        self.consent.SetValue(False)
        self.details.Clear()
        self.status.SetLabelText("请重新核对快照和镜像。")
        self.update()

    def choose(self, save):
        with wx.FileDialog(
            self, "新建健康 GPT 快照" if save else "选择原镜像的健康快照",
            defaultFile=self.disk.name + ".odgpt" if save else "",
            wildcard="OpenDisk GPT 快照|*.odgpt",
            style=wx.FD_NO_FOLLOW | (wx.FD_SAVE if save else wx.FD_OPEN | wx.FD_FILE_MUST_EXIST),
        ) as picker:
            if picker.ShowModal() == wx.ID_OK:
                self.start("save" if save else "review", picker.GetPath())

    def cancel(self):
        if self.pending and not self.committing.is_set():
            self.cancelled.set()
            if not self.writing:
                self.task.cancel()
            self.status.SetLabelText("正在取消…")
            self.stop.Disable()

    def submit(self):
        if self.plan and self.commit.IsEnabled() and self.consent.IsChecked():
            self.start("write", self.snapshot)

    def start(self, action, path):
        if self.pending or self.finished or not path:
            return
        plan = self.plan
        if action == "write" and not (plan and self.consent.IsChecked() and path == self.snapshot):
            return
        self.invalidate()
        if self.frame.disk is not self.disk or self.frame.candidate:
            self.status.SetLabelText("当前选择已变化，请关闭并重新打开。")
            return
        self.snapshot = path if action != "save" else None
        self.pending = True
        committing = self.committing = Event()
        self.writing = action == "write"
        if self.writing:
            self.frame.release_index()
            self.frame.SetStatusText("GPT 还原中", 1)
        self.update()
        digest = self.digest.GetValue().strip()
        self.status.SetLabelText("正在复核并还原，请勿关闭程序。" if self.writing else "正在核对，请稍候…")
        stop = self.cancelled = Event()
        last = -1

        def show(percent):
            if self and self.pending and self.cancelled is stop and not stop.is_set():
                self.status.SetLabelText(f"正在核对镜像内容    {percent}%" + ("，随后写入" if self.writing else ""))

        def progress(done, total):
            nonlocal last
            percent = done * 100 // total
            if percent != last:
                last = percent
                wx.CallAfter(show, percent)

        def lock_controls():
            if self and self.pending and self.cancelled is stop:
                self.stop.Disable()
                self.status.SetLabelText("正在备份、写入并验证 GPT，请勿中断。")

        def begin_commit():
            committing.set()
            wx.CallAfter(lock_controls)

        def work():
            if action == "save":
                return gps.backup(self.disk, path, cancel=stop, progress=progress)
            if action == "review":
                return gps.preflight(self.disk, path, expected_sha256=digest, cancel=stop, progress=progress)
            return write_and_reload(self.disk, lambda: gps.execute(
                self.disk, path, plan["confirmation"], expected_sha256=digest,
                progress=progress, cancel=stop, committing=begin_commit
            ))

        keys = resources(self.disk, self.frame.disks) + (("image", Path(path)),)
        self.task = self.frame.pool.submit(work, keys)
        self.task.add_done_callback(lambda future: wx.CallAfter(self.complete, future))

    def complete(self, task):
        if not self or self.frame.closed or task is not self.task:
            return
        self.pending = False
        self.result = None
        error = refresh_error = ""
        updated = None
        try:
            result = task.result()
            if self.writing:
                self.result, updated, error, refresh_error = result
            elif self.cancelled.is_set() and result["status"] != "saved":
                raise CancelledError()
            else:
                self.result = result
        except CancelledError:
            error = "任务已取消。"
        except Exception as exc:
            error = str(exc)
        if self.writing:
            self.finished = True
            self.frame.SetStatusText("OpenDisk   |   只读浏览", 1)
            self.frame.refresh_repaired_image(self.disk, updated)
        if self.result:
            state = self.result["status"]
            title = {
                "saved": "快照已保存并回读验证，请另存下方摘要。",
                "blocked": "禁止还原，请检查下方原因。",
                "unchanged": "GPT 与保护 MBR 相同，无需写入。",
                "ready": "只读核对完成。请逐项检查差异和写入范围。",
                "restored": "还原完成，双表回读验证通过。",
            }[state]
            if state == "ready":
                if self.frame.disk is self.disk and not self.frame.candidate:
                    self.plan = self.result
                else:
                    title = "当前选择已变化，请重新核对。"
            detail = describe(self.result)
        else:
            title = "操作未完成。"
            detail = error
        self.status.SetLabelText(title)
        self.details.ChangeValue("\n".join(filter(None, (detail, refresh_error))))
        self.frame.report.ChangeValue(title + "\n" + self.details.GetValue())
        self.update()
        self.Layout()
