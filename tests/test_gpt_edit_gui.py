"""Off-screen wx editor and frozen smoke on synthetic RAW files only."""

import os
from pathlib import Path
import subprocess
import sys
from threading import Event

import pytest

from opendisk import image, gpt_edit as edit, partition_map as pm
from test_gpt_edit import create, delete, synthetic
from test_gpt_repair_gui import window

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Local Windows save")


def setup_editor(frame, path, n=512):
    raw = synthetic(n)
    path.write_bytes(raw)
    frame.disks = [image.inspect(path), image.inspect(path)]
    frame.sources.rebuild()
    frame.select(0)
    assert frame.edit_btn.IsEnabled()
    return raw


def test_queue_undo_and_confirm(window,tmp_path,monkeypatch):
    import wx
    from opendisk.gpt_edit_dialog import EditDialog, CreateDialog

    frame, wait = window
    path = tmp_path/"batch.raw"
    raw = setup_editor(frame,path)
    frame.directory_index = object()
    frame.export_entries = {1:"preserve"}
    with EditDialog(frame) as dlg:
        frame.repair_dialog = dlg
        wait(lambda: not dlg.pending)
        assert not dlg.save_btn.IsEnabled() and not dlg.has_draft
        assert dlg.selected()["slot"] is None
        assert dlg.selected()["start"] == 12 * edit.MIB
        dlg.mark(1)
        assert dlg.del_btn.IsEnabled() and not dlg.add_btn.IsEnabled()
        dlg.delete()
        assert dlg.queue.ItemCount == 1 and dlg.queue.GetItemText(0,2)=="8"
        assert dlg.selected()["slot"] is None
        assert dlg.save_btn.IsEnabled() and dlg.undo_btn.IsEnabled()
        assert frame.directory_index and not frame.Close()
        dlg.undo()
        assert not dlg.save_btn.IsEnabled() and dlg.listing.ItemCount == 5
        dlg.delete()
        dlg.clear()
        assert not dlg.plan.changed and dlg.queue.ItemCount == 0
        dlg.mark(1)
        dlg.delete()

        def input_and_submit(dialog):
            assert dialog.align.Selection==0
            assert dialog.start.Value=="2048"
            dialog.start.SetValue("6144")
            dialog.amount.SetValue("20")
            dialog.unit.SetSelection(0)
            dialog.accept()
            assert dialog.operation is None
            dialog.amount.SetValue("5")
            dialog.name_field.SetValue("待保存")
            dialog.accept()
            return wx.ID_OK

        monkeypatch.setattr(CreateDialog,"ShowModal",input_and_submit)
        monkeypatch.setattr(CreateDialog,"EndModal",lambda *args:None)
        dlg.create()
        assert len(dlg.ops)==2 and dlg.plan.queue[1]["start"] == 3*edit.MIB
        assert dlg.queue.ItemCount==2 and "新建" in dlg.listing.GetItemText(1)
        assert dlg.selected()["name"]=="待保存"
        assert path.read_bytes()==raw and set(tmp_path.iterdir())=={path}
        dlg.save()  # fixture declines confirmation
        assert not dlg.pending and dlg.save_btn.IsEnabled()
        assert path.read_bytes()==raw and frame.export_entries and frame.directory_index
        entered, proceed = Event(),Event()
        real = edit.gps._apply

        def slow(*args,**kwargs):
            entered.set()
            assert proceed.wait(12)
            return real(*args,**kwargs)

        monkeypatch.setattr(edit.gps,"_apply",slow)
        monkeypatch.setattr(wx,"MessageBox",lambda *args,**kwargs:wx.YES)
        dlg.save()
        try:
            wait(lambda: entered.is_set() and not dlg.cancel_btn.IsEnabled())
            assert not frame.Close() and not dlg.Close()
            assert not dlg.save_btn.IsEnabled() and not dlg.undo_btn.IsEnabled()
            assert not frame.directory_index and not frame.export_entries
            dlg.save()
            dlg.cancel()
        finally:
            proceed.set()
        wait(lambda: not dlg.pending)
        assert dlg.result and dlg.result["verified"] and dlg.finished
        assert len(frame.disks)==1 and frame.disk.parts[0].name=="待保存"
        assert not dlg.has_draft and not dlg.save_btn.IsEnabled()
        assert Path(dlg.result["backup_path"]).is_file()
        assert path.read_bytes()[17408:-16896]==raw[17408:-16896]
        wait(lambda: frame.output.Value)


def test_menu_identity_and_discard(window,tmp_path,monkeypatch):
    import wx
    from opendisk.gpt_edit_dialog import EditDialog

    frame,wait=window
    path=tmp_path/"menu.img"
    raw=setup_editor(frame,path)
    regions=pm.regions(frame.disk)
    assert "新建分区…" in dict(frame.graph.menu_items(regions[0]))
    delete_item=dict(frame.graph.menu_items(regions[1]))["删除分区（加入待执行）…"]
    frame.select(1)
    calls=[]
    monkeypatch.setattr(frame,"edit_gpt",calls.append)
    delete_item()
    assert not calls
    dict(frame.graph.menu_items(regions[1]))["删除分区（加入待执行）…"]()
    assert calls==[regions[1]]
    with EditDialog(frame) as dlg:
        wait(lambda: not dlg.pending)
        dlg.render([delete()])
        ended=[]
        monkeypatch.setattr(EditDialog,"EndModal",lambda self,code:ended.append(code))
        dlg.dismiss(None)
        assert not ended and dlg.has_draft
        monkeypatch.setattr(wx,"MessageBox",lambda *args:wx.YES)
        dlg.dismiss(None)
        assert ended==[wx.ID_CANCEL]
    assert path.read_bytes()==raw and list(tmp_path.iterdir())==[path]
    frame.candidate=image.CandidateDisk("view",512,"RAW",512,path=path)
    frame.update_index_actions()
    assert not frame.edit_btn.IsEnabled()
    assert "新建分区…" not in dict(frame.graph.menu_items(regions[0]))


def test_cancel_before_save(window,tmp_path,monkeypatch):
    import wx
    from opendisk.gpt_edit_dialog import EditDialog

    frame,wait = window
    path = tmp_path/"cancel.raw"
    raw = setup_editor(frame,path)
    entered = Event()
    real = edit.gps._payload

    def delay(stream,disk,cancel,progress):
        entered.set()
        assert cancel.wait(10)
        return real(stream,disk,cancel,progress)

    with EditDialog(frame) as dlg:
        wait(lambda: not dlg.pending)
        dlg.render([create()])
        monkeypatch.setattr(edit.gps,"_payload",delay)
        monkeypatch.setattr(wx,"MessageBox",lambda *args:wx.YES)
        dlg.save()
        wait(entered.is_set)
        dlg.cancel()
        wait(lambda: not dlg.pending)
        assert not dlg.result and "取消" in dlg.status.Value
        assert path.read_bytes()==raw and list(tmp_path.iterdir())==[path]
        assert dlg.has_draft and dlg.save_btn.IsEnabled() and dlg.ops==[create()]
        monkeypatch.setattr(edit.gps,"_payload",real)
        dlg.save()
        wait(lambda: not dlg.pending)
        assert dlg.result["verified"] and not dlg.has_draft
        wait(lambda: frame.output.Value)


@pytest.mark.parametrize("n",[512,4096])
def test_edit_smoke(tmp_path,n):
    path=tmp_path/"fixture.raw"
    raw=synthetic(n)
    path.write_bytes(raw)
    exe=os.getenv("OPENDISK_GUI_EXE")
    root=Path(__file__).resolve().parents[1]
    command=[str(Path(exe).resolve())] if exe else [sys.executable,str(root/"start_gui.py")]
    run=subprocess.run([*command,"--smoke-test-gpt-edit",str(path)],
                       cwd=tmp_path,capture_output=True,timeout=80)
    assert run.returncode==0,run.stderr
    assert path.read_bytes()==raw and list(tmp_path.iterdir())==[path]
