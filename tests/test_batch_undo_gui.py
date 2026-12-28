"""Local .odbak review and confirmed reversal on synthetic RAW files only."""

import os
from pathlib import Path
from threading import Event

import pytest

from opendisk import gpt_edit, image, partition_map
from test_disk_actions_gui import select
from test_fat_format import GUID, MIB, SLOT, digest, prepared
from test_gpt_edit import create
from test_gpt_repair_gui import window

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows RAW image workflows")


def saved(folder, *, replace=False):
    disk = prepared(folder)
    before = digest(disk.path)
    ops = [dict(action="format", slot=SLOT, partition_guid=GUID, label="data")]
    if replace:
        ops = [
            dict(action="delete", slot=SLOT, partition_guid=GUID), create(1, 40, "新卷"),
            dict(action="format", create_index=2, label="data"),
        ]
    plan = gpt_edit.begin(disk, local=True).plan(ops)
    result = gpt_edit.save(disk, ops, plan.confirmation(disk))
    return disk.path, before, (result["backup_path"], result["undo_proof"])


def test_verify_only_then_confirm_replacement(window, tmp_path, monkeypatch):
    import wx
    from opendisk.disk_actions_dialog import DiskActionDialog

    frame, wait = window
    path, before, (backup, proof) = saved(tmp_path, replace=True)
    select(frame, path, part=0)
    formatted = digest(path)
    with DiskActionDialog(frame, "batch") as dlg:
        frame.repair_dialog = dlg
        assert dlg.preview_btn.Label == "核验并预览恢复"
        dlg.snapshot.SetValue(str(path))
        dlg.preview()
        assert ".odbak" in dlg.status.Value and not dlg.pending
        dlg.snapshot.SetValue(backup)
        dlg.preview()
        wait(lambda: not dlg.pending)
        assert not dlg.plan and not dlg.has_draft and not dlg.save_btn.IsEnabled()
        assert "仅预览" in dlg.status.Value and "不能保存" in dlg.heading.Label, dlg.status.Value
        assert "备份校验通过" in dlg.details.Value and "备份 SHA-256" in dlg.details.Value
        assert "凭据未核实" in dlg.details.Value and proof not in dlg.details.Value
        assert [dlg.queue.GetItemText(i) for i in range(dlg.queue.ItemCount)] == [
            "撤销格式化", "删除", "恢复",
        ]
        assert dlg.queue.GetItemText(0, 2) == "DATA" and dlg.queue.GetItemText(2, 6) == GUID
        dlg.save()
        assert not dlg.pending and frame.directory_index and frame.export_entries
        assert digest(path) == formatted and set(tmp_path.iterdir()) == {path, Path(backup)}
        dlg.proof.SetValue("bad")
        dlg.preview()
        assert "64" in dlg.status.Value and not dlg.pending and not dlg.queue.ItemCount
        dlg.proof.SetValue("0"*64)
        dlg.preview()
        wait(lambda: not dlg.pending)
        assert not dlg.plan and not dlg.save_btn.IsEnabled()
        dlg.proof.SetValue(proof.upper())
        dlg.preview()
        wait(lambda: not dlg.pending)
        assert dlg.plan and dlg.save_btn.IsEnabled() and dlg.has_draft, dlg.status.Value
        assert "镜像内容通过" in dlg.details.Value and dlg.plan["backup_path"] in dlg.details.Value
        assert "凭据通过" in dlg.details.Value and proof not in dlg.details.Value
        dlg.save()  # default No
        assert not dlg.pending and frame.directory_index and digest(path) == formatted
        dlg.snapshot.SetValue("")
        assert not dlg.plan and not dlg.details.Value and not dlg.save_btn.IsEnabled()
        dlg.snapshot.SetValue(backup)
        dlg.preview()
        wait(lambda: not dlg.pending)
        approvals = []

        def confirm(message, title, flags, parent):
            assert title == "保存更改" and flags & wx.NO_DEFAULT
            assert "撤销 FAT32 快速格式化 1 项" in message and backup in message and proof not in message
            assert "删除 1 个分区" in message and "恢复 1 个分区" in message
            assert "新增文件" in message and not dlg.save_btn.IsEnabled()
            dlg.save()
            approvals.append(message)
            return wx.YES

        monkeypatch.setattr(wx, "MessageBox", confirm)
        dlg.save()
        wait(lambda: not dlg.pending)
        assert len(approvals) == 1 and dlg.result and dlg.result["verified"], dlg.status.Value
        assert not dlg.save_btn.IsEnabled() and not dlg.has_draft and not frame.directory_index
        assert dlg.result["backup_sha256"] in frame.report.Value and "不能用于一键重做" in dlg.status.Value
        assert digest(path) == before and len(frame.disks) == 1
        assert set(tmp_path.iterdir()) == {path, Path(backup), Path(dlg.result["backup_path"])}
        wait(lambda: frame.output.Value)


def test_format_only_menu_and_receipt(window, tmp_path, monkeypatch):
    import wx
    from opendisk.disk_actions_dialog import DiskActionDialog

    frame, wait = window
    path, before, receipt = saved(tmp_path)
    select(frame, path)
    key = frame.disk.identity[:2]
    frame.batch_receipts[key] = receipt
    frame.batch_receipts["other"] = ("other.odbak", "f"*64)
    region = next(r for r in partition_map.regions(frame.disk) if r.index == 0)
    label = "统一备份核验与批量撤销…"
    assert frame.GetMenuBar().FindMenuItem("分区", label) != wx.NOT_FOUND
    action = dict(frame.graph.menu_items(region))[label]
    actions = []

    def submit(dlg):
        assert dlg.action == "batch" and frame.repair_dialog is dlg
        assert (dlg.snapshot.Value, dlg.proof.Value) == receipt
        actions.append(dlg.action)
        dlg.preview()
        wait(lambda: not dlg.pending)
        assert dlg.queue.ItemCount == 1 and dlg.queue.GetItemText(0) == "撤销格式化", dlg.status.Value
        assert dlg.queue.GetItemText(0, 1) == str(SLOT) and dlg.queue.GetItemText(0, 6) == GUID
        dlg.save()
        wait(lambda: not dlg.pending)
        return wx.ID_OK

    monkeypatch.setattr(DiskActionDialog, "ShowModal", submit)
    frame.select(1, read_first=False)
    action()
    assert not actions
    frame.candidate = image.CandidateDisk("候选", 512, "RAW", 512, path=path)
    assert not frame.can_disk_action("batch")
    frame.release_index()
    frame.disk_action("batch")
    assert actions == ["batch"] and frame.batch_receipts[key] == receipt
    monkeypatch.setattr(wx, "MessageBox", lambda *a: wx.YES)
    dict(frame.graph.menu_items(region))[label]()
    assert actions == ["batch", "batch"] and set(frame.batch_receipts) == {"other"}
    assert frame.repair_dialog is None and digest(path) == before
    wait(lambda: frame.output.Value)


def test_cancel_review_and_reject_later_content(window, tmp_path, monkeypatch):
    import wx
    from opendisk import gpt_batch_undo
    from opendisk.disk_actions_dialog import DiskActionDialog

    frame, wait = window
    path, _, receipt = saved(tmp_path)
    select(frame, path)
    entered = Event()
    review = gpt_batch_undo.preflight

    def paused(*args, **kwargs):
        entered.set()
        assert kwargs["cancel"].wait(10)
        return review(*args, **kwargs)

    with DiskActionDialog(frame, "batch", receipt=receipt) as dlg:
        monkeypatch.setattr(gpt_batch_undo, "preflight", paused)
        dlg.preview()
        wait(entered.is_set)
        dlg.cancel()
        wait(lambda: not dlg.pending)
        assert "取消" in dlg.status.Value and not dlg.plan and not dlg.save_btn.IsEnabled()
        assert frame.directory_index and set(tmp_path.iterdir()) == {path, Path(receipt[0])}
        monkeypatch.setattr(gpt_batch_undo, "preflight", review)
        dlg.preview()
        wait(lambda: not dlg.pending)
        assert dlg.plan and dlg.save_btn.IsEnabled(), dlg.status.Value
        with path.open("r+b") as stream:
            stream.seek(10*MIB)
            stream.write(b"LATER DATA")
        changed = digest(path)
        monkeypatch.setattr(wx, "MessageBox", lambda *a: wx.YES)
        dlg.save()
        wait(lambda: not dlg.pending)
        assert dlg.finished and not dlg.result and not dlg.save_btn.IsEnabled(), dlg.status.Value
        assert "保存未完成" in dlg.heading.Label and frame.report.Value
        assert digest(path) == changed and set(tmp_path.iterdir()) == {path, Path(receipt[0])}
        wait(lambda: frame.output.Value)
    with DiskActionDialog(frame, "batch") as dlg:
        dlg.snapshot.SetValue(receipt[0])
        dlg.preview()
        wait(lambda: not dlg.pending)
        assert dlg.queue.ItemCount == 1 and not dlg.plan and not dlg.save_btn.IsEnabled()
        assert "凭据未核实" in dlg.details.Value and "镜像内容不符" in dlg.details.Value
        assert "新文件" in dlg.status.Value and "禁止撤销" in dlg.status.Value
        assert digest(path) == changed and set(tmp_path.iterdir()) == {path, Path(receipt[0])}


def test_two_volumes_reverse_order_and_source_guard(window, tmp_path, monkeypatch):
    import wx
    from opendisk.disk_actions_dialog import DiskActionDialog

    frame, wait = window
    disk = prepared(tmp_path, length=80*MIB)
    ops = [
        dict(action="delete", slot=SLOT, partition_guid=GUID),
        create(1, 40), dict(action="format", create_index=2, label="FIRST"),
        create(41, 40), dict(action="format", create_index=4, label="SECOND"),
    ]
    plan = gpt_edit.begin(disk, local=True).plan(ops)
    result = gpt_edit.save(disk, ops, plan.confirmation(disk))
    receipt = result["backup_path"], result["undo_proof"]
    select(frame, disk.path)
    before = digest(disk.path)
    with DiskActionDialog(frame, "batch", receipt=receipt) as dlg:
        dlg.preview()
        wait(lambda: not dlg.pending)
        assert dlg.plan and dlg.queue.ItemCount == 5, dlg.status.Value
        assert [dlg.queue.GetItemText(i, 2) for i in range(2)] == ["SECOND", "FIRST"]
        assert dlg.details.Value.index("槽 3 ") < dlg.details.Value.index("槽 2 ")

        def switch_source(*args):
            frame.select(1, read_first=False)
            return wx.YES

        monkeypatch.setattr(wx, "MessageBox", switch_source)
        dlg.save()
        assert not dlg.pending and not dlg.plan and not dlg.save_btn.IsEnabled()
        assert "变化" in dlg.status.Value and digest(disk.path) == before
        assert set(tmp_path.iterdir()) == {disk.path, Path(receipt[0])}
