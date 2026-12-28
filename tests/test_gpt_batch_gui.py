"""Exercise the queued GPT and FAT32 workflow on private ordinary RAW files."""

from hashlib import sha256
import os
from pathlib import Path
from threading import Event
from zipfile import ZipFile

import pytest

from opendisk import gpt_batch, gpt_edit
from opendisk.jobs import resources
from test_disk_actions_gui import select
from test_fat_format import GUID, MIB, SLOT, digest, prepared
from test_gpt_edit import create
from test_gpt_repair_gui import window

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Local Windows RAW batches")


def enter_format(monkeypatch, label):
    import wx
    from opendisk.gpt_edit_dialog import FormatDialog

    def submit(dialog):
        dialog.label.SetValue(" leading")
        dialog.accept()
        assert not dialog.operations
        dialog.label.SetValue(label)
        dialog.accept()
        assert dialog.operation
        return wx.ID_OK

    monkeypatch.setattr(FormatDialog, "ShowModal", submit)
    monkeypatch.setattr(FormatDialog, "EndModal", lambda *args: None)


@pytest.mark.parametrize("n, kind", [(512, "basic"), (4096, "esp")])
def test_create_and_format_together(window, tmp_path, monkeypatch, n, kind):
    import wx
    from opendisk.gpt_edit_dialog import CreateDialog, EditDialog

    frame, wait = window
    path = prepared(tmp_path, n).path
    select(frame, path, part=0)
    key = frame.disk.identity[:2]
    frame.undo_receipts[key] = ("previous.odgpt", "a" * 64)
    frame.undo_receipts["unrelated"] = ("other.odgpt", "b" * 64)
    with EditDialog(frame) as dlg:
        frame.repair_dialog = dlg
        wait(lambda: not dlg.pending)
        assert dlg.selected()["slot"] == SLOT
        dlg.delete()
        assert dlg.queue.ItemCount == 1 and dlg.selected()["slot"] is None
        first = dlg.plan

        def submit(dialog):
            assert not dialog.format_check.IsChecked() and not dialog.label.IsEnabled()
            assert not dialog.label_tip.IsShown()
            assert dialog.unit.Selection == 0
            assert dialog.amount.Value == ("40" if n == 512 else "272")
            dialog.name_field.SetValue("系统与数据")
            dialog.format_check.SetValue(True)
            event = wx.CommandEvent(wx.EVT_CHECKBOX.typeId, dialog.format_check.Id)
            dialog.format_check.GetEventHandler().ProcessEvent(event)
            assert dialog.label.IsEnabled() and dialog.label_tip.IsShown()
            assert "11" in dialog.label_tip.Label and "转大写" in dialog.label_tip.Label
            dialog.label.SetValue("bad?")
            dialog.accept()
            assert not dialog.operations and dlg.plan is first
            dialog.label.SetValue("new_vol")
            dialog.amount.SetValue("2")
            dialog.accept()
            assert not dialog.operations and dlg.plan is first
            dialog.maximum()
            dialog.kind.SetSelection(list(gpt_edit.TYPES).index("msr"))
            dialog.update_format()
            assert not dialog.label.IsEnabled() and dialog.format_check.IsChecked()
            dialog.accept()
            assert not dialog.operations and dlg.plan is first
            dialog.kind.SetSelection(list(gpt_edit.TYPES).index(kind))
            dialog.update_format()
            assert ("无法启动" in dialog.note.Label) == (kind == "esp")
            with monkeypatch.context() as limits:
                limits.setattr(gpt_edit, "MAX_OPERATIONS", 2)
                dialog.accept()
                assert not dialog.operations and dlg.queue.ItemCount == 1
            dialog.accept()
            assert len(dialog.operations) == 2
            return wx.ID_OK

        monkeypatch.setattr(CreateDialog, "ShowModal", submit)
        monkeypatch.setattr(CreateDialog, "EndModal", lambda *args: None)
        dlg.create()
        assert [op["action"] for op in dlg.ops] == ["delete", "create", "format"]
        assert dlg.ops[2] == dict(action="format", create_index=2, label="new_vol")
        assert dlg.selected()["slot"] == 2 and dlg.queue.ItemCount == 3
        assert dlg.listing.GetItemText(dlg.listing.GetFirstSelected(), 4) == "NEW_VOL"
        assert dlg.queue.GetItemText(2, 1) == "快速格式化"
        assert dlg.queue.GetItemText(2, 5) == "NEW_VOL"
        assert int(dlg.queue.GetItemText(2, 9)) == dlg.plan.queue[2]["write_bytes"]
        assert not dlg.del_btn.IsEnabled() and not dlg.format_btn.IsEnabled()
        dlg.delete()
        dlg.format_partition()
        assert len(dlg.ops) == 3
        dlg.undo()
        assert len(dlg.ops) == 2 and dlg.format_btn.IsEnabled() and dlg.del_btn.IsEnabled()
        assert not dlg.plan.formats and dlg.selected()["name"] == "系统与数据"
        enter_format(monkeypatch, "data 01")
        dlg.format_partition()
        assert dlg.ops[-1] == dict(action="format", create_index=2, label="data 01")
        assert dlg.plan.queue[2]["partition_guid"] == dlg.selected()["partition_guid"]
        assert dlg.queue.GetItemText(2, 5) == "DATA 01"
        assert "无法访问" in dlg.status.Value and "撤销需统一备份" in dlg.status.Value
        assert ("无法启动" in dlg.status.Value) == (kind == "esp")
        dlg.save()  # default fixture declines
        assert not dlg.pending and dlg.has_draft and dlg.save_btn.IsEnabled()
        assert frame.directory_index and frame.export_entries
        assert list(tmp_path.iterdir()) == [path]
        with path.open("rb") as stream:
            stream.seek(MIB)
            assert stream.read(n) == b"P" * n

        confirmations = []
        entered, proceed = Event(), Event()
        apply = gpt_batch.gps._apply_changes

        def confirm(message, title, flags, parent):
            assert flags & wx.NO_DEFAULT and title == "保存更改"
            assert "新建 1 项，删除 1 项" in message and "FAT32 快速格式化 1 项" in message
            assert "DATA 01" in message and "槽 2" in message and ".odbak" in message
            assert "无法访问" in message and "保存后内容未变" in message and "读取整份镜像" in message
            assert ("无法启动" in message) == (kind == "esp")
            assert not dlg.save_btn.IsEnabled() and not dlg.undo_btn.IsEnabled()
            confirmations.append(message)
            dlg.save()
            return wx.YES

        def delayed(*args, **kwargs):
            entered.set()
            assert proceed.wait(10)
            return apply(*args, **kwargs)

        monkeypatch.setattr(wx, "MessageBox", confirm)
        monkeypatch.setattr(gpt_batch.gps, "_apply_changes", delayed)
        dlg.save()
        try:
            wait(lambda: entered.is_set() and not dlg.cancel_btn.IsEnabled())
            assert not frame.Close() and not dlg.Close()
            assert not frame.directory_index and not frame.export_entries
            assert not dlg.format_btn.IsEnabled() and not dlg.save_btn.IsEnabled()
            dlg.cancel()
            dlg.save()
        finally:
            proceed.set()
        wait(lambda: not dlg.pending)
        assert len(confirmations) == 1
        assert dlg.finished and dlg.result and dlg.result["verified"], dlg.status.Value
        assert dlg.result["formatted"] == 1 and len(dlg.result["undo_proof"]) == 64
        assert set(frame.undo_receipts) == {"unrelated"}
        assert frame.batch_receipts[key] == (dlg.result["backup_path"], dlg.result["undo_proof"])
        assert "统一备份核验与批量撤销" in dlg.status.Value and dlg.result["backup_sha256"] in frame.report.Value
        assert "单独保留" in frame.report.Value and dlg.result["undo_proof"] in frame.report.Value
        archive = Path(dlg.result["backup_path"])
        assert archive.suffix == ".odbak" and set(tmp_path.iterdir()) == {path, archive}
        assert sha256(archive.read_bytes()).hexdigest() == dlg.result["backup_sha256"]
        with ZipFile(archive) as backup:
            assert backup.read("fat32-2.bin")[:n] == b"P" * n and backup.read("gpt.bin")
        assert len(frame.disks) == 1 and frame.disk.parts[0].name == "系统与数据"
        assert frame.disk.parts[0].boot_hint == "FAT32?"
        with path.open("rb") as stream:
            stream.seek(MIB + 71)
            assert stream.read(11) == b"DATA 01    "
        wait(lambda: frame.output.Value)


def test_dpi_layout_and_volume_hint(window, tmp_path):
    import wx
    from opendisk.gpt_edit_dialog import CreateDialog, EditDialog

    frame, wait = window
    path = prepared(tmp_path, length=2*MIB).path
    select(frame, path)
    with EditDialog(frame) as dlg:
        wait(lambda: not dlg.pending)
        dlg.Layout()
        screen = wx.Display(max(0, wx.Display.GetFromWindow(frame))).GetClientArea()
        assert dlg.Size.width <= screen.width
        if screen.width >= dlg.FromDIP(1312):
            assert dlg.ClientSize.width >= dlg.FromDIP(1270)
            columns = [dlg.queue.GetColumnWidth(i) for i in range(dlg.queue.ColumnCount)]
            assert sum(columns) <= dlg.queue.ClientSize.width
            assert dlg.queue.GetTextExtent(GUID).width <= columns[-1]
        with CreateDialog(dlg, dlg.selected(), dlg.disk.sector) as child:
            child.kind.SetSelection(list(gpt_edit.TYPES).index("esp"))
            child.format_check.SetValue(True)
            child.update_format()
            child.Layout()
            assert child.label_tip.IsShown() and child.label.IsEnabled()
            assert child.label.Rect.bottom < child.label_tip.Rect.top
            assert child.label_tip.Rect.bottom < child.note.Rect.top
            for ctrl in (child.format_check, child.label_tip, child.note):
                lines = ctrl.Label.splitlines()
                assert ctrl.Size.width >= max(ctrl.GetTextExtent(line).width for line in lines)
                assert ctrl.Size.height >= len(lines) * ctrl.GetTextExtent(lines[0]).height


def test_format_existing_only_cancel_and_retry(window, tmp_path, monkeypatch):
    import wx
    from opendisk.gpt_edit_dialog import EditDialog

    frame, wait = window
    path = prepared(tmp_path).path
    select(frame, path, part=0)
    with EditDialog(frame) as dlg:
        frame.repair_dialog = dlg
        wait(lambda: not dlg.pending)
        enter_format(monkeypatch, "")
        assert dlg.format_btn.IsEnabled()
        dlg.format_partition()
        assert dlg.ops == [dict(action="format", slot=SLOT, partition_guid=GUID, label="")]
        assert dlg.plan.layout == dlg.session.original and dlg.save_btn.IsEnabled()
        assert dlg.queue.GetItemText(0, 5) == "无卷标"
        assert not dlg.format_btn.IsEnabled() and not dlg.del_btn.IsEnabled()
        dlg.undo()
        assert not dlg.has_draft and dlg.format_btn.IsEnabled() and not dlg.save_btn.IsEnabled()
        dlg.format_partition()
        dlg.clear()
        assert not dlg.formats and not dlg.queue.ItemCount
        dlg.mark(1)
        dlg.format_partition()
        entered = Event()
        stage = gpt_batch._stage

        def delayed(output, stream, disk, plan, cancel, progress):
            entered.set()
            assert cancel.wait(10)
            return stage(output, stream, disk, plan, cancel, progress)

        monkeypatch.setattr(wx, "MessageBox", lambda *args: wx.YES)
        monkeypatch.setattr(gpt_batch, "_stage", delayed)
        dlg.save()
        wait(entered.is_set)
        dlg.cancel()
        wait(lambda: not dlg.pending)
        assert not dlg.result and dlg.has_draft and dlg.save_btn.IsEnabled()
        assert "取消" in dlg.status.Value and list(tmp_path.iterdir()) == [path]
        monkeypatch.setattr(gpt_batch, "_stage", stage)
        dlg.save()
        wait(lambda: not dlg.pending)
        assert dlg.result and dlg.result["formatted"] == 1, dlg.status.Value
        assert frame.disk.parts[0].boot_hint == "FAT32?"
        wait(lambda: frame.output.Value)


@pytest.mark.parametrize("kind,attrs", [("msr", 0), ("recovery", 0), ("basic", 1 << 60)])
def test_filter_format_targets(window, tmp_path, kind, attrs):
    from opendisk.gpt_edit_dialog import EditDialog

    frame, wait = window
    path = prepared(tmp_path, kind=kind, attrs=attrs, length=2*MIB).path
    select(frame, path, part=0)
    with EditDialog(frame) as dlg:
        wait(lambda: not dlg.pending)
        assert dlg.selected()["slot"] == SLOT and not dlg.format_btn.IsEnabled()
        dlg.format_partition()
        assert not dlg.has_draft and not dlg.save_btn.IsEnabled()
        dlg.mark(0)
        assert dlg.selected()["slot"] is None and not dlg.format_btn.IsEnabled()
        assert frame.directory_index and list(tmp_path.iterdir()) == [path]


def test_second_create_reference_and_return_to_gpt_only(window, tmp_path, monkeypatch):
    import wx
    from opendisk.gpt_edit_dialog import EditDialog

    frame, wait = window
    path = prepared(tmp_path, length=80*MIB).path
    select(frame, path, part=0)
    with EditDialog(frame) as dlg:
        frame.repair_dialog = dlg
        wait(lambda: not dlg.pending)
        dlg.delete()
        dlg.render([
            *dlg.ops, create(1, 40), dict(action="format", create_index=2, label="one"),
            create(41, 40),
        ], 41*MIB)
        enter_format(monkeypatch, "two")
        dlg.format_partition()
        assert dlg.ops[-1] == dict(action="format", create_index=4, label="two")
        assert [v.label for v in dlg.plan.formats] == ["ONE", "TWO"]
        assert "FAT32 快速格式化 2 项" in dlg.save_message()
        proceed, entered = Event(), Event()

        def block():
            entered.set()
            return proceed.wait(10)

        monkeypatch.setattr(wx, "MessageBox", lambda *args: wx.YES)
        busy = frame.pool.submit(block, resources(frame.disk, frame.disks))
        try:
            wait(entered.is_set)
            dlg.save()
            assert dlg.pending and not dlg.task.running()
            dlg.cancel()
            wait(lambda: not dlg.pending)
            assert dlg.task.cancelled() and dlg.has_draft and len(dlg.ops) == 5
            assert frame.disk is dlg.disk and list(tmp_path.iterdir()) == [path]
        finally:
            proceed.set()
        wait(busy.done)
        dlg.undo()
        dlg.undo()
        dlg.undo()
        assert not dlg.plan.formats and [op["action"] for op in dlg.ops] == ["delete", "create"]
        assert ".odgpt" in dlg.save_message() and "快速格式化" not in dlg.save_message()
        frame.batch_receipts[frame.disk.identity[:2]] = ("previous.odbak", "a"*64)
        dlg.save()
        wait(lambda: not dlg.pending)
        assert dlg.result and dlg.result["undo_proof"], dlg.status.Value
        backup = Path(dlg.result["backup_path"])
        assert backup.suffix == ".odgpt" and set(tmp_path.iterdir()) == {path, backup}
        assert frame.undo_receipts[frame.disk.identity[:2]] == (str(backup), dlg.result["undo_proof"])
        assert not frame.batch_receipts
        wait(lambda: frame.output.Value)


def test_failed_verify_reports_rollback_and_refreshes(window, tmp_path, monkeypatch):
    import wx
    from opendisk.gpt_edit_dialog import EditDialog

    frame, wait = window
    path = prepared(tmp_path).path
    before = digest(path)
    select(frame, path, part=0)

    def fail(*args, **kwargs):
        raise OSError("模拟回读失败")

    with EditDialog(frame) as dlg:
        wait(lambda: not dlg.pending)
        dlg.delete()
        dlg.render([*dlg.ops, create(1, 40), dict(action="format", create_index=2, label="test")])
        monkeypatch.setattr(wx, "MessageBox", lambda *args: wx.YES)
        monkeypatch.setattr(gpt_batch.fat32, "_verify", fail)
        dlg.save()
        wait(lambda: not dlg.pending)
        assert dlg.finished and not dlg.result and not dlg.save_btn.IsEnabled()
        assert "已回滚" in dlg.status.Value and ".odbak" in frame.report.Value
        assert frame.disk is not dlg.disk and len(frame.disks) == 1 and not frame.export_entries
        assert digest(path) == before
        wait(lambda: frame.output.Value)
