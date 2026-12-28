"""Use the real wx event queue with device enumeration disabled."""

import os
from pathlib import Path
import subprocess
import sys
from threading import Event

import pytest

from opendisk import compare, image
from test_compare import pair
from test_gpt_repair import sample
from test_gpt_repair_gui import window


def test_gui_comparison(window, tmp_path):
    from opendisk.compare_dialog import CompareDialog

    frame, wait = window
    left, right = pair(tmp_path, sample(), sample(damaged=None))
    frame.disks = [image.Disk("mock", 512, "RAW", 512, number=5), left, right]
    frame.sources.rebuild()
    frame.select(0)
    assert not frame.compare_btn.IsEnabled()
    frame.select(1)
    assert frame.compare_btn.IsEnabled()
    frame.candidate = image.CandidateDisk("mock", 512, "RAW", 512, path=left.path)
    frame.update_index_actions()
    assert not frame.compare_btn.IsEnabled()
    frame.release_index()
    with CompareDialog(frame) as dlg:
        assert dlg.choices == [left, right] and dlg.right is right
        dlg.region.SetSelection(2)
        dlg.change()
        assert not dlg.start.IsEnabled() and dlg.length.GetValue() == "16896"
        dlg.run()
        wait(lambda: dlg.task is None)
        assert dlg.report == compare.compare_images(left, right, region="primary")
        assert dlg.rows.GetItemText(0, 2) == "528"
        assert dlg.rows.GetItemText(0, 5) == "1 + 16"
        assert dlg.report["left"]["sha256"] in dlg.hashes.GetValue()
        assert dlg.report["runs"][0]["right"]["hex"].upper() in dlg.preview.GetValue()
        assert dlg.to_right.IsEnabled()
        frame.directory_index = object()
        dlg.locate("right")  # The fixture declines discarding the current index.
        assert dlg.jump is None and frame.directory_index is not None
        frame.directory_index = None
        dlg.region.SetSelection(0)
        dlg.change()
        assert not dlg.to_right.IsEnabled() and not dlg.hashes.GetValue()
        dlg.length.SetValue("not a number")
        dlg.run()
        assert "整数" in dlg.status.GetLabel()
        dlg.length.SetValue(str(left.size))
        dlg.run()
        wait(lambda: dlg.task is None)
        assert "超出" in dlg.status.GetLabel() and dlg.rows.GetItemCount() == 0
        dlg.region.SetSelection(1)
        dlg.change()
        dlg.run()
        wait(lambda: dlg.task is None)
        assert dlg.report["equal"] and "一致" in dlg.status.GetLabel()
        assert not dlg.to_left.IsEnabled()


def test_pages_and_cancel(window, tmp_path, monkeypatch):
    import wx
    from opendisk.compare_dialog import CompareDialog

    frame, wait = window
    frame.disks = list(pair(tmp_path, bytes(512), b"\x00\x01" * 256))
    frame.sources.rebuild()
    frame.select(0)

    def click(button):
        button.GetEventHandler().ProcessEvent(wx.CommandEvent(wx.EVT_BUTTON.typeId, button.GetId()))

    with CompareDialog(frame) as dlg:
        click(dlg.go)
        wait(lambda: dlg.task is None)
        assert dlg.next.IsEnabled() and not dlg.prev.IsEnabled()
        assert dlg.rows.GetItemCount() == 50
        click(dlg.next)
        wait(lambda: dlg.task is None)
        assert dlg.prev.IsEnabled() and dlg.rows.GetItemText(0, 2) == "101"
        click(dlg.prev)
        wait(lambda: dlg.task is None)
        assert dlg.rows.GetItemText(0, 2) == "1"
        dlg.right_start.SetValue("1")
        assert not dlg.report and not dlg.next.IsEnabled()
        entered = Event()
        original = compare.compare_images

        def delayed(*args, **kwargs):
            entered.set()
            assert kwargs["cancel"].wait(5)
            return original(*args, **kwargs)

        monkeypatch.setattr(compare, "compare_images", delayed)
        dlg.right_start.SetValue("0")
        click(dlg.go)
        wait(entered.is_set)
        assert dlg.cancel_btn.IsEnabled() and not dlg.other.IsEnabled()
        click(dlg.cancel_btn)
        wait(lambda: dlg.task is None)
        assert not dlg.report and "取消" in dlg.status.GetLabel()
        assert dlg.go.IsEnabled() and not dlg.to_right.IsEnabled()


def test_recheck_page_and_same_source_jump(window, tmp_path, monkeypatch):
    from opendisk.compare_dialog import CompareDialog

    frame, wait = window
    left, right = pair(tmp_path, bytes(512), b"\x00\x01" * 256)
    frame.disks = [left, right]
    frame.sources.rebuild()
    frame.select(0)
    with CompareDialog(frame) as dlg:
        dlg.run()
        wait(lambda: dlg.task is None)
        assert dlg.next.IsEnabled()
        # File size and modification time alone cannot establish page identity.
        st = right.path.stat()
        right.path.write_bytes(b"\x00\x02" * 256)
        os.utime(right.path, ns=(st.st_atime_ns, st.st_mtime_ns))
        dlg.page(True)
        dlg.page(True)
        wait(lambda: dlg.task is None)
        assert not dlg.report and "变化" in dlg.status.GetLabel()
        assert not dlg.next.IsEnabled() and dlg.rows.GetItemCount() == 0

    def jump(dlg):
        import wx
        dlg.jump = (left, 15)
        return wx.ID_OK

    frame.last_hit = (b"abc", 100)
    monkeypatch.setattr(CompareDialog, "ShowModal", jump)
    frame.compare_images()
    wait(lambda: frame.output.GetStringSelection() == "00")
    assert frame.last_hit is None and frame.disk is left
    assert "15" in frame.GetStatusBar().GetStatusText()


@pytest.mark.parametrize("sector", [512, 4096])
def test_compare_window_smoke(tmp_path, sector):
    good, bad = sample(sector, damaged=None), sample(sector)
    left, right = pair(tmp_path, good, bad)
    exe = os.getenv("OPENDISK_GUI_EXE")
    root = Path(__file__).resolve().parents[1]
    cmd = [str(Path(exe).resolve())] if exe else [sys.executable, str(root / "start_gui.py")]
    run = subprocess.run(
        [*cmd, "--smoke-test-compare", str(left.path), str(right.path)],
        capture_output=True, cwd=tmp_path, timeout=45,
    )
    assert run.returncode == 0, run.stderr
    assert left.path.read_bytes() == good and right.path.read_bytes() == bad
    assert set(tmp_path.iterdir()) == {left.path, right.path}
