"""wx disk management on fresh local synthetic RAW files, without device inventory."""

import os
from pathlib import Path
from threading import Event

import pytest

from opendisk import gpt_edit, gpt_init, gpt_undo, image, partition_map
from test_fat_format import GUID, MIB, SLOT, prepared
from test_gpt_edit import create, delete, prepare, synthetic
from test_gpt_repair_gui import window

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Local Windows RAW operations")


def select(frame, path, part=-1):
    frame.disks = [image.inspect(path), image.inspect(path)]
    frame.sources.rebuild()
    frame.select(0, part, read_first=False)
    frame.directory_index = object()
    frame.export_entries = {1: "original"}


def edited(tmp_path, n=512):
    before = synthetic(n)
    disk, session = prepare(tmp_path, before)
    ops = [delete(), create(3, 5)]
    saved = gpt_edit.save(disk, ops, session.plan(ops).confirmation(disk))
    return disk.path, before, (saved["backup_path"], saved["undo_proof"])


@pytest.mark.parametrize("sector", [512, 4096])
def test_undo_saved_edit(window, tmp_path, monkeypatch, sector):
    import wx
    from opendisk.disk_actions_dialog import DiskActionDialog

    frame, wait = window
    path, before, receipt = edited(tmp_path, sector)
    edited_bytes = path.read_bytes()
    select(frame, path)
    with DiskActionDialog(frame, "undo", receipt=receipt) as dlg:
        frame.repair_dialog = dlg
        assert (dlg.snapshot.Value, dlg.proof.Value) == receipt
        assert not dlg.has_draft and not dlg.save_btn.IsEnabled()
        dlg.preview()
        wait(lambda: not dlg.pending)
        assert dlg.has_draft and dlg.save_btn.IsEnabled(), dlg.status.Value
        assert not frame.Close()
        assert dlg.queue.ItemCount == 2
        assert [dlg.queue.GetItemText(i) for i in range(2)] == ["删除", "恢复"]
        assert [dlg.queue.GetItemText(i, 1) for i in range(2)] == ["2", "8"]
        assert "主分区项" in dlg.details.Value and dlg.plan["backup_path"] in dlg.details.Value
        assert receipt[1] not in dlg.details.Value
        dlg.save()  # the default test confirmation is No
        assert dlg.has_draft and not dlg.pending and frame.directory_index and frame.export_entries
        assert path.read_bytes() == edited_bytes
        assert set(tmp_path.iterdir()) == {path, Path(receipt[0])}
        entered, proceed = Event(), Event()
        apply = gpt_undo.gps._apply

        def delay(*args, **kwargs):
            entered.set()
            assert proceed.wait(10)
            apply(*args, **kwargs)

        monkeypatch.setattr(gpt_undo.gps, "_apply", delay)
        monkeypatch.setattr(wx, "MessageBox", lambda *args: wx.YES)
        dlg.save()
        try:
            wait(lambda: entered.is_set() and not dlg.cancel_btn.IsEnabled())
            assert not frame.Close() and not dlg.Close()
            assert not dlg.save_btn.IsEnabled() and not dlg.preview_btn.IsEnabled()
            assert not frame.directory_index and not frame.export_entries
            dlg.cancel()
            dlg.save()
        finally:
            proceed.set()
        wait(lambda: not dlg.pending)
        assert dlg.result and dlg.result["verified"], dlg.status.Value
        assert dlg.finished and not dlg.has_draft and not dlg.save_btn.IsEnabled()
        assert len(frame.disks) == 1 and frame.disk.parts[0].name == "同名"
        assert dlg.result["backup_sha256"] in frame.report.Value
        assert "不能用于一键重做" in dlg.status.Value
        assert path.read_bytes() == before
        wait(lambda: frame.output.Value)


def test_undo_manual_receipt_and_invalidation(window, tmp_path, monkeypatch):
    import wx
    from opendisk.disk_actions_dialog import DiskActionDialog

    frame, wait = window
    path, _, (snapshot, proof) = edited(tmp_path)
    select(frame, path)
    edited_bytes = path.read_bytes()
    with DiskActionDialog(frame, "undo") as dlg:
        dlg.snapshot.SetValue(snapshot)
        dlg.preview()
        assert "64" in dlg.status.Value and not dlg.pending
        dlg.proof.SetValue("0" * 64)
        dlg.preview()
        wait(lambda: not dlg.pending)
        assert not dlg.plan and "凭据" in dlg.status.Value
        dlg.proof.SetValue(proof.upper())
        dlg.preview()
        wait(lambda: not dlg.pending)
        assert dlg.plan and dlg.save_btn.IsEnabled()
        dlg.proof.SetValue("bad")
        assert not dlg.plan and not dlg.save_btn.IsEnabled() and not dlg.queue.ItemCount
        dlg.proof.SetValue(proof)
        dlg.preview()
        wait(lambda: not dlg.pending)

        def switch_source(*args):
            assert not dlg.save_btn.IsEnabled()
            frame.select(1, read_first=False)
            return wx.YES

        monkeypatch.setattr(wx, "MessageBox", switch_source)
        dlg.save()
        assert not dlg.pending and not dlg.plan and "变化" in dlg.status.Value
        assert path.read_bytes() == edited_bytes and set(tmp_path.iterdir()) == {path, Path(snapshot)}


@pytest.mark.parametrize("sector", [512, 4096])
def test_initialize_and_refresh(window, tmp_path, monkeypatch, sector):
    import wx
    from opendisk.disk_actions_dialog import DiskActionDialog

    frame, wait = window
    path = tmp_path / "blank.bin"
    path.write_bytes(bytes(4 << 20))
    select(frame, path)
    original = frame.disk
    choice = (512, 4096).index(sector)
    with DiskActionDialog(frame, "init") as dlg:
        frame.repair_dialog = dlg
        dlg.preview()
        assert dlg.sector.Selection == wx.NOT_FOUND and not dlg.plan and not dlg.pending
        dlg.sector.SetSelection(choice)
        dlg.preview()
        wait(lambda: not dlg.pending)
        assert dlg.plan and dlg.plan["sector"] == sector, dlg.status.Value
        assert dlg.queue.GetItemText(0, 6) == dlg.plan["disk_guid"]
        assert str(sector) in dlg.details.Value and original.sector == 512
        assert frame.directory_index and not any(path.read_bytes())
        # A programmatic change can bypass EVT_CHOICE. Save must still reject it.
        monkeypatch.setattr(wx, "MessageBox", lambda *args: wx.YES)
        dlg.sector.SetSelection(1 - choice)
        dlg.save()
        assert not dlg.pending and not dlg.plan and not any(path.read_bytes())
        dlg.sector.SetSelection(choice)
        dlg.preview()
        wait(lambda: not dlg.pending)
        dlg.save()
        wait(lambda: not dlg.pending)
        assert dlg.result and dlg.result["verified"], dlg.status.Value
        assert original.sector == 512 and frame.disk.sector == sector
        assert len(frame.disks) == 1 and frame.disk.style == "GPT" and not frame.disk.parts
        assert frame.disk.gpt_health["mirror_agreement"] and not frame.export_entries
        assert Path(dlg.result["backup_path"]).is_file()
        wait(lambda: frame.output.Value)


def test_cancel_before_commit_then_retry(window, tmp_path, monkeypatch):
    import wx
    from opendisk.disk_actions_dialog import DiskActionDialog

    frame, wait = window
    path = tmp_path / "cancel.img"
    path.write_bytes(bytes(1 << 20))
    select(frame, path)
    entered, execute = Event(), gpt_init.execute

    def delayed(*args, **kwargs):
        entered.set()
        assert kwargs["cancel"].wait(10)
        return execute(*args, **kwargs)

    with DiskActionDialog(frame, "init") as dlg:
        dlg.sector.SetSelection(0)
        dlg.preview()
        wait(lambda: not dlg.pending)
        monkeypatch.setattr(wx, "MessageBox", lambda *args: wx.YES)
        monkeypatch.setattr(gpt_init, "execute", delayed)
        dlg.save()
        wait(entered.is_set)
        dlg.cancel()
        wait(lambda: not dlg.pending)
        assert dlg.has_draft and "取消" in dlg.status.Value
        assert not dlg.result and not any(path.read_bytes()) and list(tmp_path.iterdir()) == [path]
        monkeypatch.setattr(gpt_init, "execute", execute)
        dlg.save()
        wait(lambda: not dlg.pending)
        assert dlg.result and dlg.result["verified"]
        wait(lambda: frame.output.Value)


def test_frame_menu_receipt_and_source_guard(window, tmp_path, monkeypatch):
    import wx
    from opendisk.disk_actions_dialog import DiskActionDialog

    frame, wait = window
    path, before, receipt = edited(tmp_path)
    select(frame, path)
    key = frame.disk.identity[:2]
    frame.undo_receipts[key] = receipt
    region = next(r for r in partition_map.regions(frame.disk) if r.index == 0)
    item = "撤销已保存的 GPT 编辑…"
    action = dict(frame.graph.menu_items(region))[item]
    opened = []

    def review(dlg):
        opened.append(dlg.action)
        assert frame.repair_dialog is dlg and (dlg.snapshot.Value, dlg.proof.Value) == receipt
        dlg.preview()
        wait(lambda: not dlg.pending)
        dlg.save()
        wait(lambda: not dlg.pending)
        return wx.ID_CANCEL

    monkeypatch.setattr(DiskActionDialog, "ShowModal", review)
    frame.select(1, read_first=False)
    action()
    assert not opened
    frame.candidate = image.CandidateDisk("候选", 512, "RAW", 512, path=path)
    assert not any(frame.can_disk_action(a) for a in ("format", "undo", "init"))
    frame.release_index()
    frame.disk_action("undo")  # decline saving
    assert opened == ["undo"] and frame.undo_receipts[key] == receipt
    monkeypatch.setattr(wx, "MessageBox", lambda *args: wx.YES)
    dict(frame.graph.menu_items(region))[item]()
    assert opened == ["undo", "undo"] and key not in frame.undo_receipts
    assert frame.repair_dialog is None and path.read_bytes() == before
    wait(lambda: frame.output.Value)


@pytest.mark.parametrize("n, kind", [(512, "basic"), (4096, "esp")])
def test_format_real_slot_and_backup(window, tmp_path, monkeypatch, n, kind):
    import wx
    from opendisk.disk_actions_dialog import DiskActionDialog

    frame, wait = window
    path = prepared(tmp_path, n, kind).path
    select(frame, path, part=0 if n == 512 else 1)
    region = next(r for r in partition_map.regions(frame.disk) if r.index == 0)
    assert "FAT32 快速格式化…" in dict(frame.graph.menu_items(region))
    with DiskActionDialog(frame, "format", region=region if n == 4096 else None) as dlg:
        frame.repair_dialog = dlg
        wait(lambda: not dlg.pending)
        assert dlg.part.Selection == 0 and GUID in dlg.part.StringSelection, dlg.status.Value
        dlg.label.SetValue(" 空格")
        dlg.preview()
        wait(lambda: not dlg.pending)
        assert not dlg.plan and "卷标" in dlg.status.Value
        dlg.label.SetValue("data 01")
        dlg.preview()
        wait(lambda: not dlg.pending)
        assert dlg.plan and dlg.plan["slot"] == SLOT and dlg.plan["partition_guid"] == GUID
        assert dlg.queue.GetItemText(0, 2) == "DATA 01"
        assert "根目录簇" in dlg.details.Value and "主引导扇区" in dlg.details.Value
        assert "第一份 FAT 表" in dlg.details.Value and "第二份 FAT 表" in dlg.details.Value
        dlg.label.SetValue("new_label")
        assert not dlg.save_btn.IsEnabled() and not dlg.plan
        dlg.preview()
        wait(lambda: not dlg.pending)
        dlg.save()
        assert not dlg.pending and frame.export_entries and list(tmp_path.iterdir()) == [path]
        prefix = dlg.plan["write_bytes"]
        with path.open("rb") as f:
            before = f.read(MIB)
            old = f.read(prefix)

        def confirm(message, title, flags, parent):
            assert "所有文件都将丢失" in message and "NEW_LABEL" in message and GUID in message
            assert "撤销 GPT 编辑不能还原格式化" in message
            assert ("系统可能无法启动" in message) == (kind == "esp")
            assert flags & wx.NO_DEFAULT and not dlg.save_btn.IsEnabled()
            return wx.YES

        monkeypatch.setattr(wx, "MessageBox", confirm)
        dlg.save()
        wait(lambda: not dlg.pending)
        assert dlg.result and dlg.result["verified"] and not dlg.save_btn.IsEnabled(), dlg.status.Value
        assert Path(dlg.result["backup_path"]).read_bytes() == old
        assert frame.disk.parts[0].boot_hint == "FAT32?" and not frame.export_entries
        with path.open("rb") as f:
            assert f.read(MIB) == before
            assert f.read(n)[71:82] == b"NEW_LABEL  "
            f.seek(frame.disk.parts[1].offset)
            assert f.read(n) == b"Q" * n
        wait(lambda: frame.output.Value)


@pytest.mark.parametrize("kind, attrs", [("basic", 1 << 60), ("msr", 0), ("recovery", 0)])
def test_format_never_selects_neighbor(window, tmp_path, kind, attrs):
    import wx
    from opendisk.disk_actions_dialog import DiskActionDialog

    frame, wait = window
    path = prepared(tmp_path, kind=kind, attrs=attrs, length=2 * MIB).path
    select(frame, path, part=0)
    with DiskActionDialog(frame, "format") as dlg:
        wait(lambda: not dlg.pending)
        assert dlg.part.Count == 1 and dlg.part.Selection == wx.NOT_FOUND
        assert GUID not in dlg.part.GetString(0) and not dlg.save_btn.IsEnabled()
        dlg.preview()
        assert not dlg.pending and not dlg.plan and "请选择" in dlg.status.Value
        assert frame.directory_index and list(tmp_path.iterdir()) == [path]


def test_changed_format_source_refreshes_on_failure(window, tmp_path, monkeypatch):
    import wx
    from opendisk.disk_actions_dialog import DiskActionDialog

    frame, wait = window
    path = prepared(tmp_path).path
    select(frame, path, part=0)
    original = frame.disk
    with DiskActionDialog(frame, "format") as dlg:
        wait(lambda: not dlg.pending)
        dlg.preview()
        wait(lambda: not dlg.pending)
        assert dlg.plan and dlg.plan["label"] == ""
        with path.open("r+b") as f:
            f.seek(MIB)
            f.write(b"CHANGED")
        monkeypatch.setattr(wx, "MessageBox", lambda *args: wx.YES)
        dlg.save()
        wait(lambda: not dlg.pending)
        assert dlg.finished and not dlg.result and "变化" in dlg.status.Value
        assert not dlg.save_btn.IsEnabled() and not frame.directory_index
        assert frame.disk is not original and len(frame.disks) == 1
        with path.open("rb") as f:
            f.seek(MIB)
            assert f.read(7) == b"CHANGED"
        assert list(tmp_path.iterdir()) == [path]
        wait(lambda: frame.output.Value)


def test_queued_preview_can_be_dismissed(window, tmp_path, monkeypatch):
    import wx
    from opendisk.disk_actions_dialog import DiskActionDialog
    from opendisk.jobs import resources

    frame, wait = window
    path = tmp_path / "queued.dd"
    path.write_bytes(bytes(MIB))
    select(frame, path)
    assert frame.can_disk_action("init") and not frame.can_disk_action("format")
    entered, proceed = Event(), Event()

    def block():
        entered.set()
        return proceed.wait(10)

    task = frame.pool.submit(block, resources(frame.disk, frame.disks))
    try:
        wait(entered.is_set)
        with DiskActionDialog(frame, "init") as dlg:
            dlg.sector.SetSelection(0)
            dlg.preview()
            assert dlg.pending and dlg.cancel_btn.IsEnabled() and dlg.close.IsEnabled()
            assert not dlg.task.running()
            ended = []
            monkeypatch.setattr(DiskActionDialog, "EndModal", lambda self, code: ended.append(code))
            dlg.dismiss(None)
            assert dlg.task.cancelled() and ended == [wx.ID_CANCEL]
    finally:
        proceed.set()
    wait(task.done)
    assert frame.directory_index and list(tmp_path.iterdir()) == [path]


def test_preview_refuses_nonzero_image(window, tmp_path):
    from opendisk.disk_actions_dialog import DiskActionDialog

    frame, wait = window
    path = tmp_path / "middle.img"
    before = bytes(MIB) + b"X" + bytes(MIB - 1)
    path.write_bytes(before)
    select(frame, path)
    with DiskActionDialog(frame, "init") as dlg:
        dlg.sector.SetSelection(1)
        dlg.preview()
        wait(lambda: not dlg.pending)
        assert "非零" in dlg.status.Value and not dlg.plan and not dlg.save_btn.IsEnabled()
        assert frame.directory_index and path.read_bytes() == before
        assert list(tmp_path.iterdir()) == [path]
