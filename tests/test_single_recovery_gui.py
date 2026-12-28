"""Drive the recovery window on disposable, independently interrupted RAW files."""

from pathlib import Path
import os
import subprocess
import sys
from unittest.mock import MagicMock

import pytest

from test_disk_actions_gui import select
from test_fat_format import digest
from test_gpt_repair import WINDOWS
from test_gpt_repair_gui import window
from test_single_recovery_faults import ORDER, torn

pytestmark = WINDOWS


@pytest.mark.parametrize("op, goal", [
    ("edit", "新建或删除分区前"), ("init", "初始化前的全零镜像"), ("format", "独立格式化前"),
])
def test_single_preview_confirmation_and_refresh(window, torn, op, goal, monkeypatch):
    import wx
    from opendisk.disk_actions_dialog import DiskActionDialog, REGIONS

    frame, wait = window
    select(frame, torn.path)
    assert frame.can_disk_action("recovery")
    files = {p: digest(p) for p in torn.path.parent.iterdir()}
    with DiskActionDialog(frame, "recovery") as dlg:
        frame.repair_dialog = dlg
        assert not dlg.save_btn.IsEnabled() and not dlg.has_draft
        picker = MagicMock()
        dialog = picker.return_value.__enter__.return_value
        dialog.ShowModal.return_value = wx.ID_OK
        dialog.GetPath.return_value = str(torn.source)
        monkeypatch.setattr(wx, "FileDialog", picker)
        dlg.choose()
        assert all(ext in picker.call_args.kwargs["wildcard"] for ext in ("*.odgpt", "*.bak", "*.odbak"))
        assert dlg.snapshot.Value == str(torn.source)
        dlg.sector.SetSelection(0)
        dlg.preview()
        wait(lambda: not dlg.pending)
        assert dlg.has_draft and dlg.save_btn.IsEnabled(), dlg.status.Value
        assert dlg.plan["operation"] == op and goal in dlg.heading.Label
        assert str(torn.rescue) in dlg.details.Value and "本机日志通过" in dlg.details.Value
        order = {
            dlg.queue.GetItemText(i, 3): dlg.queue.GetItemText(i)
            for i in range(dlg.queue.ItemCount) if dlg.queue.GetItemText(i, 3) != "—"
        }
        assert order == {str(i): REGIONS[name] for i, name in enumerate(ORDER[op], 1)}
        assert sum(dlg.queue.GetItemText(i, 2) == "部分写入" for i in range(dlg.queue.ItemCount)) == 1
        dlg.save()  # Decline the first confirmation.
        assert dlg.has_draft and not dlg.pending and frame.directory_index
        assert files == {p: digest(p) for p in torn.path.parent.iterdir()}
        messages = []

        def approve(message, title, flags, parent):
            assert title == "保存更改" and flags & wx.NO_DEFAULT and not dlg.save_btn.IsEnabled()
            assert str(torn.source) in message and str(torn.rescue) in message
            assert goal in message and "512 B" in message
            messages.append(message)
            return wx.YES

        monkeypatch.setattr(wx, "MessageBox", approve)
        dlg.save()
        wait(lambda: not dlg.pending)
        assert len(messages) == 1 and dlg.result and dlg.result["verified"], dlg.status.Value
        assert not dlg.has_draft and not dlg.save_btn.IsEnabled() and not frame.directory_index
        assert dlg.result["backup_sha256"] in frame.report.Value and len(frame.disks) == 1
        assert digest(torn.path) == torn.original and digest(torn.source) == torn.backup
        assert torn.rescue.read_bytes() == torn.raw
        if op == "init":
            assert frame.disk.style == "RAW" and not frame.disk.parts and frame.can_disk_action("init")
        else:
            assert frame.disk.gpt_health["mirror_agreement"] and frame.disk.parts
        wait(lambda: frame.output.Value)


@pytest.mark.parametrize("op", ["edit", "init", "format"])
def test_single_refuses_later_payload(window, torn, op, monkeypatch):
    import wx
    from opendisk.disk_actions_dialog import DiskActionDialog

    frame, wait = window
    select(frame, torn.path)
    with DiskActionDialog(frame, "recovery") as dlg:
        dlg.snapshot.SetValue(str(torn.source))
        dlg.sector.SetSelection(0)
        dlg.preview()
        wait(lambda: not dlg.pending)
        assert dlg.save_btn.IsEnabled(), dlg.status.Value
        with torn.path.open("r+b") as stream:
            stream.seek(torn.disk.size // 2)
            stream.write(b"new content")
        changed = {p: digest(p) for p in torn.path.parent.iterdir()}
        monkeypatch.setattr(wx, "MessageBox", lambda *a: wx.YES)
        dlg.save()
        wait(lambda: not dlg.pending)
        assert not dlg.result and dlg.finished and not dlg.save_btn.IsEnabled()
        assert "保存未完成" in dlg.heading.Label
        wait(lambda: frame.output.Value)
    with DiskActionDialog(frame, "recovery") as dlg:
        dlg.snapshot.SetValue(str(torn.source))
        dlg.sector.SetSelection(0)
        dlg.preview()
        wait(lambda: not dlg.pending)
        assert not dlg.plan and not dlg.save_btn.IsEnabled(), dlg.status.Value
        assert "禁止写入" in dlg.heading.Label and "只读诊断" in dlg.status.Value
        assert changed == {p: digest(p) for p in torn.path.parent.iterdir()}


@pytest.mark.parametrize("sector", [512, 4096])
def test_single_recovery_smoke(tmp_path, sector):
    exe = os.getenv("OPENDISK_GUI_EXE")
    start = Path(__file__).resolve().parents[1] / "start_gui.py"
    command = [str(Path(exe).resolve())] if exe else [sys.executable, str(start)]
    result = subprocess.run(
        [*command, "--smoke-test-single-recovery", str(sector)], cwd=tmp_path,
        capture_output=True, timeout=120,
    )
    assert result.returncode == 0, result.stderr
    assert not list(tmp_path.iterdir())
