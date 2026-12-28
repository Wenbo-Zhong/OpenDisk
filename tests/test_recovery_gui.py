"""Review and recover only freshly-created temporary images. No device enumeration."""
from pathlib import Path
import os
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import patch

import pytest

from opendisk import gpt_edit, gpt_repair, gpt_snapshot, image, partition_map
from test_disk_actions_gui import select
from test_fat_format import GUID, MIB, SLOT, digest, prepared
from test_gpt_edit import create
from test_gpt_repair_gui import window

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows RAW recovery")
LABEL = "写入中断诊断与恢复…"


@pytest.fixture(autouse=True)
def temp_profile(monkeypatch):
    with TemporaryDirectory() as profile:
        monkeypatch.setenv("LOCALAPPDATA", profile)
        yield


def interrupted(folder, *, stop=5):
    """Prevent the normal exception handler from undoing our simulated interruption."""
    disk = prepared(folder)
    original = digest(disk.path)
    ops = [
        dict(action="delete", slot=SLOT, partition_guid=GUID), create(1, 40, "数据"),
        dict(action="format", create_index=2, label="DATA"),
    ]
    plan = gpt_edit.begin(disk, local=True).plan(ops)

    def crash(stream, disk, current, expected, changes, *, journal, **kwargs):
        for step, (_, pos, _, data) in enumerate(changes, 1):
            journal.intent(pos, data)
            if step == stop == 5:
                data = data[:len(data)//2]
            gpt_repair._write(stream, pos, data)
            if step == stop:
                raise OSError("GUI test interruption")

    with patch.object(gpt_snapshot, "_apply_changes", crash), pytest.raises(OSError, match="GUI test"):
        gpt_edit.save(disk, ops, plan.confirmation(disk))
    backup = plan.backup_path(disk)
    assert backup.is_file() and digest(disk.path) != original
    return disk.path, backup, original


def test_conflicting_tables_entry_and_scope(window, tmp_path, monkeypatch):
    import wx
    from opendisk.disk_actions_dialog import DiskActionDialog

    frame, wait = window
    path, backup, old = interrupted(tmp_path, stop=2)
    select(frame, path)
    assert frame.disk.gpt_health["mirror_agreement"] is False and not frame.can_edit_gpt()
    assert frame.can_disk_action("recovery")
    assert frame.GetMenuBar().FindMenuItem("分区", LABEL) != wx.NOT_FOUND
    region = partition_map.regions(frame.disk)[0]
    open_dialog = dict(frame.graph.menu_items(region))[LABEL]
    dialogs = []

    def submit(dlg):
        dialogs.append(dlg.action)
        assert dlg.action == "recovery" and dlg.Title+"…" == LABEL
        dlg.snapshot.SetValue(str(backup))
        dlg.sector.SetSelection(0)
        dlg.preview()
        wait(lambda: not dlg.pending)
        assert dlg.plan and dlg.plan["status"] == "ready", dlg.status.Value
        assert sum(dlg.queue.GetItemText(i, 3) != "—" for i in range(dlg.queue.ItemCount)) == 2
        dlg.save()
        wait(lambda: not dlg.pending)
        assert dlg.result["verified"] and frame.disk.gpt_health["mirror_agreement"] is True
        return wx.ID_OK

    monkeypatch.setattr(DiskActionDialog, "ShowModal", submit)
    monkeypatch.setattr(wx, "MessageBox", lambda *args: wx.YES)
    frame.select(1, read_first=False)
    open_dialog()  # a menu belonging to a stale selection must do nothing
    assert not dialogs
    frame.candidate = image.CandidateDisk("候选", 512, "RAW", 512, path=path)
    assert not frame.can_disk_action("recovery") and LABEL not in dict(frame.graph.menu_items(region))
    frame.release_index()
    dict(frame.graph.menu_items(region))[LABEL]()
    assert dialogs == ["recovery"] and frame.repair_dialog is None and len(frame.disks) == 1
    assert digest(path) == old
    wait(lambda: frame.output.Value)
    frame.disk.number = 0
    assert not frame.can_disk_action("recovery")
    frame.disk.number = None
    frame.disk.path = path.with_suffix(".vhdx")
    assert not frame.can_disk_action("recovery")


def test_partial_fat_preview_then_save(window, tmp_path, monkeypatch):
    import wx
    from opendisk.disk_actions_dialog import DiskActionDialog

    frame, wait = window
    path, backup, original = interrupted(tmp_path)
    select(frame, path)
    files = {p: digest(p) for p in tmp_path.iterdir()}
    with DiskActionDialog(frame, "recovery") as dlg:
        frame.repair_dialog = dlg
        assert dlg.preview_btn.Label == "诊断并预览恢复" and not dlg.save_btn.IsEnabled()
        dlg.snapshot.SetValue(str(path))
        dlg.preview()
        assert ".odbak" in dlg.status.Value and not dlg.pending
        dlg.snapshot.SetValue(str(backup))
        dlg.preview()
        assert "512" in dlg.status.Value and not dlg.pending
        dlg.sector.SetSelection(0)
        dlg.preview()
        wait(lambda: not dlg.pending)
        assert dlg.plan and dlg.has_draft and dlg.save_btn.IsEnabled(), dlg.status.Value
        assert "尚未写入" in dlg.heading.Label and "本机日志通过" in dlg.details.Value
        assert dlg.queue.ItemCount == len(dlg.plan["regions"])
        fat = next(i for i in range(dlg.queue.ItemCount) if dlg.queue.GetItemText(i) == "第一份 FAT 表")
        assert dlg.queue.GetItemText(fat, 2) == "部分写入" and dlg.queue.GetItemText(fat, 3) != "—"
        assert dlg.plan["backup_path"] in dlg.details.Value and "主表头" in dlg.details.Value
        dlg.save()  # user declines
        assert dlg.has_draft and not dlg.pending and frame.directory_index
        assert files == {p: digest(p) for p in tmp_path.iterdir()}
        dlg.sector.SetSelection(1)
        dlg.save()  # changed controls, even if wx never sent EVT_CHOICE
        assert not dlg.pending and not dlg.plan and not dlg.queue.ItemCount
        dlg.sector.SetSelection(0)
        dlg.preview()
        wait(lambda: not dlg.pending)
        approvals = []

        def confirm(message, title, flags, parent):
            assert title == "保存更改" and flags & wx.NO_DEFAULT and not dlg.save_btn.IsEnabled()
            assert str(backup) in message and dlg.plan["backup_path"] in message
            assert "恢复至本批首次保存前" in message and "512 B" in message
            dlg.save()  # ignore reentrant submission
            approvals.append(message)
            return wx.YES

        monkeypatch.setattr(wx, "MessageBox", confirm)
        dlg.save()
        wait(lambda: not dlg.pending)
        assert len(approvals) == 1 and dlg.result and dlg.result["verified"], dlg.status.Value
        assert not dlg.has_draft and not dlg.save_btn.IsEnabled() and not frame.directory_index
        assert dlg.result["backup_sha256"] in frame.report.Value and digest(path) == original
        assert digest(backup) == files[backup] and Path(dlg.result["backup_path"]).is_file()
        assert frame.disk.gpt_health["mirror_agreement"] and len(frame.disks) == 1
        wait(lambda: frame.output.Value)


def test_cancel_and_later_write_refusal(window, tmp_path, monkeypatch):
    import wx
    from opendisk import gpt_recovery
    from opendisk.disk_actions_dialog import DiskActionDialog

    frame, wait = window
    path, backup, _ = interrupted(tmp_path)
    select(frame, path)
    entered = Event()
    review = gpt_recovery.preflight

    def paused(*args, **kwargs):
        entered.set()
        assert kwargs["cancel"].wait(10)
        return review(*args, **kwargs)

    with DiskActionDialog(frame, "recovery") as dlg:
        dlg.snapshot.SetValue(str(backup))
        dlg.sector.SetSelection(0)
        monkeypatch.setattr(gpt_recovery, "preflight", paused)
        dlg.preview()
        wait(entered.is_set)
        dlg.cancel()
        wait(lambda: not dlg.pending)
        assert "取消" in dlg.status.Value and not dlg.has_draft and not dlg.save_btn.IsEnabled()
        monkeypatch.setattr(gpt_recovery, "preflight", review)
        dlg.preview()
        wait(lambda: not dlg.pending)
        assert dlg.plan and dlg.save_btn.IsEnabled(), dlg.status.Value
        with path.open("r+b") as stream:
            stream.seek(12*MIB)
            stream.write(b"later file contents")
        files = {p: digest(p) for p in tmp_path.iterdir()}
        monkeypatch.setattr(wx, "MessageBox", lambda *a: wx.YES)
        dlg.save()
        wait(lambda: not dlg.pending)
        assert not dlg.result and dlg.finished and not dlg.save_btn.IsEnabled()
        assert "保存未完成" in dlg.heading.Label
        assert {p: digest(p) for p in tmp_path.iterdir()} == files
        wait(lambda: frame.output.Value)
    with DiskActionDialog(frame, "recovery") as dlg:
        dlg.snapshot.SetValue(str(backup))
        dlg.sector.SetSelection(0)
        dlg.preview()
        wait(lambda: not dlg.pending)
        assert not dlg.plan and not dlg.save_btn.IsEnabled() and dlg.queue.ItemCount, dlg.status.Value
        assert "禁止写入" in dlg.heading.Label and "只读诊断" in dlg.status.Value
        assert "其他数据核对不符" in dlg.details.Value
        dlg.save()
        assert not dlg.pending and {p: digest(p) for p in tmp_path.iterdir()} == files


@pytest.mark.parametrize("sector", [512, 4096])
def test_recovery_smoke(tmp_path, sector):
    exe = os.getenv("OPENDISK_GUI_EXE")
    start = Path(__file__).resolve().parents[1] / "start_gui.py"
    command = [str(Path(exe).resolve())] if exe else [sys.executable, str(start)]
    result = subprocess.run(
        [*command, "--smoke-test-recovery", str(sector)], cwd=tmp_path,
        capture_output=True, timeout=120,
    )
    assert result.returncode == 0, result.stderr
    assert not list(tmp_path.iterdir())
