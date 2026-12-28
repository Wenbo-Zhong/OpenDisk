"""Exercise the GUI with disposable RAW files and mocked virtual disks."""

import os
from pathlib import Path
import subprocess
import sys
from threading import Event
import time
from unittest.mock import MagicMock, Mock

import pytest

from opendisk import gpt_repair, image, virtual_gpt
from test_gpt_repair import sample


@pytest.fixture
def window(monkeypatch):
    wx = pytest.importorskip("wx")
    from opendisk.gui import Frame

    app = wx.GetApp() or wx.App(False)
    monkeypatch.setattr(wx, "MessageBox", lambda *args, **kwargs: wx.ID_CANCEL)
    frame = Frame(load_devices=False)

    def wait(predicate):
        end = time.monotonic() + 10
        while not predicate() and time.monotonic() < end:
            app.Yield()
            time.sleep(0.01)
        assert predicate()

    try:
        yield frame, wait
    finally:
        frame.repair_dialog = None
        frame.Close()
        app.Yield()


def test_gpt_repair_scope(window, tmp_path):
    from opendisk.gpt_repair_dialog import GPTRepairDialog

    frame, wait = window
    path = tmp_path / "健康.img"
    raw = sample(damaged=None)
    path.write_bytes(raw)
    disk = image.inspect(path)
    frame.disks = [image.Disk("模拟设备", disk.size, "GPT", 512, number=0), disk]
    frame.sources.rebuild()
    frame.select(0)
    assert not frame.repair_btn.IsEnabled()
    frame.select(1)
    assert frame.repair_btn.IsEnabled()
    frame.candidate = image.CandidateDisk("候选卷", disk.size, "RAW", 512, path=path)
    frame.update_index_actions()
    assert not frame.repair_btn.IsEnabled()
    frame.release_index()
    with GPTRepairDialog(frame) as dialog:
        wait(lambda: not dialog.pending)
        assert not dialog.plan and not dialog.consent.IsEnabled()
        assert not dialog.commit.IsEnabled()
        dialog.submit()
    assert path.read_bytes() == raw and list(tmp_path.iterdir()) == [path]


@pytest.mark.skipif(os.name != "nt", reason="Local repair requires Windows")
@pytest.mark.parametrize("sector,side", [(512, "primary"), (4096, "backup")])
def test_gpt_repair_commit(window, tmp_path, monkeypatch, sector, side):
    from opendisk.gpt_repair_dialog import GPTRepairDialog

    frame, wait = window
    path = tmp_path / "临时 & 样本.img"
    before = sample(sector, damaged=side)
    path.write_bytes(before)
    frame.disks = [image.inspect(path), image.inspect(path)]
    frame.sources.rebuild()
    frame.select(1, 0)
    frame.directory_index = object()
    frame.index_path = "old.odix"
    frame.export_entries = {1: "old"}
    entered, proceed = Event(), Event()
    execute = gpt_repair.execute

    def delayed(*args):
        entered.set()
        assert proceed.wait(10)
        return execute(*args)

    monkeypatch.setattr(gpt_repair, "execute", delayed)
    with GPTRepairDialog(frame) as dialog:
        frame.repair_dialog = dialog
        wait(lambda: not dialog.pending)
        plan = dialog.plan
        assert plan and plan["target"] == side
        assert plan["backup_path"] in dialog.details.GetValue()
        assert "LBA" in dialog.details.GetValue()
        assert not dialog.commit.IsEnabled()
        dialog.submit()
        assert path.read_bytes() == before and list(tmp_path.iterdir()) == [path]
        dialog.consent.SetValue(True)
        dialog.update()
        dialog.submit()
        try:
            wait(entered.is_set)
            assert not dialog.commit.IsEnabled() and not dialog.close.IsEnabled()
            assert not dialog.Close() and not frame.Close()
            assert frame.directory_index is None and frame.index_path is None
            assert not frame.export_entries
        finally:
            proceed.set()
        wait(lambda: not dialog.pending)
        assert dialog.result["status"] == "repaired"
        assert not dialog.commit.IsEnabled() and not dialog.consent.IsEnabled()
        assert len(frame.disks) == 1 and frame.disk.gpt_health["mirror_agreement"]
        assert Path(plan["backup_path"]).read_bytes() == before[
            plan["offset"] : plan["offset"] + plan["length"]
        ]
        assert path.read_bytes() == sample(sector, damaged=None)
        wait(lambda: frame.output.GetValue())


@pytest.mark.skipif(os.name != "nt", reason="Local repair requires Windows")
@pytest.mark.parametrize("missing", [False, True])
def test_gpt_repair_changed_after_review(window, tmp_path, missing):
    from opendisk.gpt_repair_dialog import GPTRepairDialog

    frame, wait = window
    path = tmp_path / "changed.img"
    path.write_bytes(sample())
    frame.disks = [image.inspect(path)]
    frame.sources.rebuild()
    frame.select(0)
    with GPTRepairDialog(frame) as dialog:
        wait(lambda: not dialog.pending)
        assert dialog.plan
        changed = sample(damaged="backup")
        path.write_bytes(changed)
        if missing:
            path = path.rename(tmp_path / "moved.img")
        dialog.consent.SetValue(True)
        dialog.update()
        dialog.submit()
        wait(lambda: not dialog.pending)
        assert not dialog.result and "未完成" in dialog.status.GetLabel()
        assert not dialog.commit.IsEnabled()
        if missing:
            assert not frame.disk and not frame.disks
        else:
            assert frame.disk.gpt_health["layout_source"] == "primary"
            wait(lambda: frame.output.GetValue())
        assert path.read_bytes() == changed and list(tmp_path.iterdir()) == [path]


@pytest.mark.skipif(os.name != "nt", reason="Local repair requires Windows")
def test_gpt_repair_smoke(tmp_path):
    path = tmp_path / "input.img"
    raw = sample()
    path.write_bytes(raw)
    exe = os.getenv("OPENDISK_GUI_EXE")
    root = Path(__file__).resolve().parents[1]
    cmd = [str(Path(exe).resolve())] if exe else [sys.executable, str(root / "start_gui.py")]
    run = subprocess.run(
        [*cmd, "--smoke-test-gpt-repair", str(path)],
        capture_output=True,
        cwd=tmp_path,
        timeout=45,
    )
    assert run.returncode == 0, run.stderr
    assert path.read_bytes() == raw and list(tmp_path.iterdir()) == [path]


@pytest.fixture
def virtual_target(monkeypatch, tmp_path):
    # The selected file and its disk number are fictitious. No attach or device I/O.
    path = str(tmp_path / "测试 & 已附加.vhdx")
    plan = dict(
        status="ready",
        reason="主表损坏",
        source="backup",
        target="primary",
        vhd_path=path,
        device_number=37,
        size=16 << 20,
        sector=512,
        offset=512,
        length=512 + 16384,
        write_bytes=512,
        writes=[{"offset": 512, "length": 512}],
        confirmation="preview-token",
        backup_path=path + ".gpt.bak",
    )
    monkeypatch.setattr(virtual_gpt, "preflight", Mock(return_value=plan))
    monkeypatch.setattr(virtual_gpt, "execute", Mock())
    monkeypatch.setattr(gpt_repair, "execute", Mock())
    yield path, plan
    gpt_repair.execute.assert_not_called()


def test_virtual_gpt_picker(window, virtual_target, monkeypatch):
    import wx

    frame, _ = window
    path, _ = virtual_target
    picker = MagicMock()
    picker.return_value.__enter__.return_value = picker.return_value
    picker.return_value.ShowModal.side_effect = [wx.ID_CANCEL, wx.ID_OK]
    picker.return_value.GetPath.return_value = path
    monkeypatch.setattr(wx, "FileDialog", picker)
    review = Mock()
    monkeypatch.setattr(frame, "review_gpt", review)
    # Selecting a device from the tree cannot bypass the separate file picker.
    frame.disks = [image.Disk("模拟设备", 1 << 20, "GPT", 512, number=0)]
    frame.sources.rebuild()
    frame.select(0)
    assert not frame.repair_btn.IsEnabled()
    button = frame.virtual_repair_btn
    assert button.IsEnabled()
    button.GetEventHandler().ProcessEvent(wx.CommandEvent(wx.EVT_BUTTON.typeId, button.Id))
    review.assert_not_called()
    picker.return_value.GetPath.assert_not_called()
    menu = frame.GetMenuBar().GetMenu(2)
    item = next(i for i in menu.GetMenuItems() if "VHD/VHDX" in i.GetItemLabelText())
    frame.GetEventHandler().ProcessEvent(wx.CommandEvent(wx.EVT_MENU.typeId, item.Id))
    assert picker.call_count == 2
    assert "*.vhd;*.vhdx" in picker.call_args.kwargs["wildcard"]
    review.assert_called_once_with(vhd_path=path)
    virtual_gpt.execute.assert_not_called()


def test_virtual_extension_cannot_use_raw_button(window, virtual_target, tmp_path):
    frame, _ = window
    raw = tmp_path / "sample.img"
    raw.write_bytes(sample())
    disk = image.inspect(raw)
    disk.path = Path(virtual_target[0])
    frame.disks = [disk]
    frame.sources.rebuild()
    frame.select(0, 0)
    assert not frame.repair_btn.IsEnabled()
    assert frame.virtual_repair_btn.IsEnabled()
    frame.repair_gpt()
    virtual_gpt.preflight.assert_not_called()


@pytest.mark.parametrize("fail", [False, True])
def test_virtual_gpt_confirmation(window, virtual_target, fail):
    from opendisk.gpt_repair_dialog import GPTRepairDialog

    frame, wait = window
    path, plan = virtual_target
    unrelated = image.Disk("模拟设备", 1 << 20, "GPT", 512, number=0)
    frame.disks = [unrelated]
    frame.sources.rebuild()
    frame.select(0)
    started, proceed = Event(), Event()

    def delayed(*args):
        started.set()
        assert proceed.wait(10)
        if fail:
            raise OSError("写入失败，已回滚")
        return dict(plan, status="repaired")

    virtual_gpt.execute.side_effect = delayed
    with GPTRepairDialog(frame, vhd_path=path) as dialog:
        frame.repair_dialog = dialog
        wait(lambda: not dialog.pending)
        virtual_gpt.preflight.assert_called_once_with(path)
        assert dialog.disk is None and dialog.path.GetValue() == path
        assert "磁盘 37" in dialog.target.GetLabelText()
        assert Path(path).name in dialog.target.GetLabelText()
        assert "整盘块设备" in dialog.target.GetLabelText()
        assert "脱机" in dialog.notice.GetLabelText()
        assert plan["backup_path"] in dialog.details.GetValue()
        assert "LBA 1" in dialog.details.GetValue()
        assert not dialog.consent.IsChecked() and not dialog.commit.IsEnabled()
        dialog.submit()
        virtual_gpt.execute.assert_not_called()
        dialog.consent.SetValue(True)
        dialog.update()
        dialog.submit()
        try:
            wait(started.is_set)
            assert not dialog.close.IsEnabled() and not dialog.commit.IsEnabled()
            assert not dialog.Close() and not frame.Close()
            dialog.submit()
        finally:
            proceed.set()
        wait(lambda: not dialog.pending)
        assert dialog.close.IsEnabled() and not dialog.commit.IsEnabled()
        assert bool(dialog.result) is not fail
        report = frame.report.GetValue()
        assert path in report and "磁盘 37" in report and plan["backup_path"] in report
        assert ("已回滚" if fail else "回读验证通过") in report
        assert frame.disk is unrelated and frame.disks == [unrelated]
        virtual_gpt.execute.assert_called_once_with(path, plan["confirmation"])


@pytest.mark.parametrize(
    "case", ["blocked", "healthy", "error", "changed", "unknown", "zero"]
)
def test_virtual_gpt_preview_only(window, virtual_target, case):
    from opendisk.gpt_repair_dialog import GPTRepairDialog

    frame, wait = window
    path, plan = virtual_target
    if case == "error":
        virtual_gpt.preflight.side_effect = ValueError("虚拟磁盘必须脱机")
    elif case == "changed":
        plan["vhd_path"] = path + ".other.vhd"
    elif case in ("unknown", "zero"):
        plan["device_number"] = None if case == "unknown" else 0
    else:
        plan.update(status=case, reason="无须修复" if case == "healthy" else "双表冲突")
    with GPTRepairDialog(frame, vhd_path=path) as dialog:
        wait(lambda: not dialog.pending)
        assert not dialog.plan and not dialog.consent.IsEnabled()
        assert not dialog.commit.IsEnabled()
        if case == "error":
            assert "脱机" in dialog.details.GetValue()
        elif case in ("changed", "unknown", "zero"):
            assert "禁止写入" in dialog.status.GetLabel()
        else:
            assert plan["reason"] in dialog.details.GetValue()
        dialog.submit()
    virtual_gpt.execute.assert_not_called()


def test_virtual_gpt_smoke_is_read_only(window, virtual_target):
    from start_gui import smoke_virtual_gpt

    frame, _ = window
    path, plan = virtual_target
    assert smoke_virtual_gpt(frame, path, time.monotonic() + 10)
    plan["status"] = "blocked"
    assert not smoke_virtual_gpt(frame, path, time.monotonic() + 10)
    virtual_gpt.execute.assert_not_called()
