"""Review a single GPT mirror replacement before authorizing a local write."""

from concurrent.futures import CancelledError
from pathlib import Path

import wx

from . import export_target as target, gpt_repair, image, partition_map, virtual_gpt
from .jobs import resources


def describe(plan):
    sides = {"primary": "主表", "backup": "备份表"}
    sector = plan["sector"]
    done = plan["status"] == "repaired"

    def span(item):
        start = item["offset"]
        end = start + item["length"] - 1
        first, last = start // sector, end // sector
        lba = str(first) if first == last else f"{first}–{last}"
        return f"LBA {lba}（字节 {start:,}–{end:,}）"

    kind = "虚拟磁盘容量" if "vhd_path" in plan else "镜像大小"
    lines = [
        f"{kind} {plan['size']:,} B    逻辑扇区 {sector} B",
        f"依据有效的 GPT {sides[plan['source']]}重建{sides[plan['target']]}。",
        "",
        "请保留原始扇区备份" if done else "写入前新建原始扇区备份",
        plan["backup_path"],
        f"备份范围    {span(plan)}",
        "",
        f"{'已写入' if done else '计划覆盖'} {plan['write_bytes']:,} B，范围含首尾扇区",
        *(span(item) for item in plan["writes"]),
    ]
    return "\n".join(lines)


def repair_and_reload(disk, confirmation):
    return write_and_reload(disk, lambda: gpt_repair.execute(disk, confirmation))


def write_and_reload(disk, operation):
    # An exception may occur after the first write. Always discard the old view.
    result = updated = None
    error = refresh_error = ""
    try:
        result = operation()
    except CancelledError:
        error = "已取消复核，未写入镜像。"
    except Exception as exc:
        error = str(exc)
    try:
        selected = getattr(disk, "selected_path", disk.path)
        with target.pinned_image(selected) as path, target.locked_file(path, "rb") as stream:
            if path != disk.path or image.identity(stream)[:2] != disk.identity[:2]:
                raise ValueError("路径已指向另一个文件")
            updated = partition_map.open_for_display(path, disk.sector)
    except Exception as exc:
        refresh_error = f"无法刷新，已关闭此镜像。请重新打开。{exc}"
    return result, updated, error, refresh_error


class GPTRepairDialog(wx.Dialog):
    def __init__(self, frame, *, vhd_path=None):
        virtual = vhd_path is not None
        super().__init__(
            frame,
            title="修复虚拟磁盘 GPT" if virtual else "修复镜像 GPT",
            style=wx.DEFAULT_DIALOG_STYLE | wx.RESIZE_BORDER,
        )
        self.frame = frame
        # Only the file picker selects a virtual target. Ignore the device tree.
        self.disk = None if virtual else frame.disk
        self.vhd_path = vhd_path
        self.device_number = None
        self.plan = self.result = None
        self.pending = False
        box = wx.BoxSizer(wx.VERTICAL)
        self.status = wx.StaticText(self, label="正在只读预检 GPT 主表和备份表…")
        self.status.SetFont(self.status.GetFont().Bold())
        box.Add(self.status, 0, wx.ALL, 12)
        self.target = wx.StaticText(
            self,
            label="目标虚拟磁盘（整盘块设备）" if virtual else "目标镜像（整盘）",
            style=wx.ST_ELLIPSIZE_END | wx.ST_NO_AUTORESIZE,
        )
        box.Add(self.target, 0, wx.EXPAND | wx.LEFT | wx.RIGHT, 12)
        self.path = wx.TextCtrl(
            self,
            value=str(vhd_path if virtual else self.disk.path),
            style=wx.TE_READONLY,
        )
        box.Add(self.path, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.TOP, 12)
        self.details = wx.TextCtrl(
            self,
            size=self.FromDIP((640, 245)),
            style=wx.TE_MULTILINE | wx.TE_READONLY,
        )
        box.Add(self.details, 1, wx.EXPAND | wx.ALL, 12)
        self.notice = wx.StaticText(
            self,
            label=(
                "需管理员权限。仅支持本机固定盘上的独立 VHD/VHDX（无父盘），须已附加、脱机且可写。\n"
                "确认后将直接写入虚拟磁盘的 GPT 扇区。请先保留副本，保持脱机，勿强制退出。"
                if virtual
                else "修复会直接修改镜像，建议先保留完整副本。写入期间请勿断电或强制退出。"
            ),
        )
        self.notice.SetForegroundColour("#984608")
        box.Add(self.notice, 0, wx.LEFT | wx.RIGHT, 12)
        self.consent = wx.CheckBox(
            self,
            label="已核对虚拟磁盘文件、磁盘号和扇区范围，同意写入此虚拟磁盘"
            if virtual
            else "已核对镜像和扇区范围，同意修改此镜像",
        )
        self.consent.Disable()
        self.consent.Bind(wx.EVT_CHECKBOX, self.update)
        box.Add(self.consent, 0, wx.ALL, 12)
        line = wx.BoxSizer(wx.HORIZONTAL)
        line.AddStretchSpacer()
        self.commit = wx.Button(
            self, label="备份并写入虚拟磁盘" if virtual else "备份并写入"
        )
        self.commit.Disable()
        self.commit.Bind(wx.EVT_BUTTON, self.submit)
        line.Add(self.commit, 0, wx.RIGHT, 10)
        self.close = wx.Button(self, wx.ID_CANCEL, "关闭")
        self.close.SetDefault()
        self.close.Bind(wx.EVT_BUTTON, self.dismiss)
        line.Add(self.close)
        box.Add(line, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 12)
        self.Bind(wx.EVT_CLOSE, self.dismiss)
        self.Bind(wx.EVT_CHAR_HOOK, self.key)
        self.SetSizerAndFit(box)
        self.SetMinSize(self.GetSize())
        self.CentreOnParent()
        if virtual:
            self.run(lambda: virtual_gpt.preflight(vhd_path))
        else:
            self.run(lambda: gpt_repair.preflight(self.disk, local=True))

    def key(self, event):
        if event.GetKeyCode() != wx.WXK_ESCAPE or not self.pending:
            event.Skip()

    def dismiss(self, event):
        if self.pending:
            if isinstance(event, wx.CloseEvent) and event.CanVeto():
                event.Veto()
        else:
            self.EndModal(wx.ID_CANCEL)

    def run(self, work, *, write=False):
        self.pending = True
        self.close.Disable()
        if self.vhd_path is None:
            keys = resources(self.disk, self.frame.disks)
        else:
            keys = [("image", Path(self.vhd_path))]
            if write:
                keys.append(("disk", self.device_number))
        task = self.frame.pool.submit(work, keys)
        task.add_done_callback(lambda f: wx.CallAfter(self.finish, f, write))

    def finish(self, task, write):
        if not self or self.frame.closed:
            return
        self.pending = False
        self.close.Enable()
        try:
            value = task.result()
        except Exception as exc:
            if write:
                self.completed(None, error=str(exc))
            else:
                self.status.SetLabelText("预检未完成，未执行写入。")
                self.details.ChangeValue(str(exc))
        else:
            if write:
                self.completed(value)
            else:
                self.reviewed(value)
        self.Layout()

    def reviewed(self, plan):
        if self.vhd_path is not None:
            number, path = plan.get("device_number"), plan.get("vhd_path")
            if (
                type(number) is int
                and number > 0
                and path
                and Path(path) == Path(self.vhd_path).absolute()
            ):
                self.device_number = number
                self.target.SetLabelText(
                    f"磁盘 {number} · 整盘块设备    {Path(path).name}"
                )
                self.path.ChangeValue(path)
            elif plan["status"] == "ready":
                self.status.SetLabelText("无法核对文件路径和虚拟磁盘号，禁止写入。")
                return
        if plan["status"] == "ready" and plan.get("confirmation"):
            self.plan = plan
            self.status.SetLabelText("只读预检完成，尚未写入。")
            self.details.ChangeValue(describe(plan))
            self.consent.Enable()
        else:
            self.status.SetLabelText(
                "GPT 双表一致，无需修复。"
                if plan["status"] == "healthy"
                else "不能执行修复，未写入。"
            )
            self.details.ChangeValue(plan["reason"])

    def update(self, event=None):
        self.commit.Enable(
            bool(self.plan and not self.pending and self.consent.IsChecked())
        )

    def submit(self, event=None):
        if (
            self.pending
            or not self.plan
            or not self.commit.IsEnabled()
            or not self.consent.IsChecked()
        ):
            return
        confirmation = self.plan["confirmation"]
        self.backup_path = self.plan["backup_path"]
        self.plan = None
        self.consent.SetValue(False)
        self.consent.Disable()
        self.commit.Disable()
        if self.vhd_path is None:
            if self.frame.disk is not self.disk or not self.frame.can_review_gpt():
                self.status.SetLabelText("当前选择已变化，请重新预检。")
                return
            self.frame.release_index()
        self.frame.SetStatusText("GPT 备份与写入", 1)
        self.status.SetLabelText("正在复核、备份、写入并回读验证，请等待完成。")
        if self.vhd_path is not None:
            self.run(lambda: virtual_gpt.execute(self.vhd_path, confirmation), write=True)
        else:
            self.run(lambda: repair_and_reload(self.disk, confirmation), write=True)

    def completed(self, value, error=""):
        self.frame.SetStatusText("OpenDisk   |   只读浏览", 1)
        refresh_error = ""
        if self.vhd_path is None:
            updated = None
            if value is not None:
                self.result, updated, error, refresh_error = value
            self.frame.refresh_repaired_image(self.disk, updated)
        else:
            self.result = value
        if self.result and self.result["status"] == "repaired":
            title = "GPT 修复完成，回读验证通过。"
            text = describe(self.result)
        else:
            title = "修复未完成，请核对目标与备份状态。"
            if self.result:
                error = self.result["reason"]
            text = f"{error}\n\n计划备份位置（请核实备份是否完整）\n{self.backup_path}"
        if self.vhd_path is not None:
            title = f"虚拟磁盘 {self.device_number} · " + title
            text = self.path.GetValue() + "\n" + text
        self.status.SetLabelText(title)
        self.details.ChangeValue("\n".join(filter(None, (text, refresh_error))))
        self.frame.report.ChangeValue(title + "\n" + self.details.GetValue())
