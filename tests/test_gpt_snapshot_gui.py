"""wx controls with no device inventory. All writes target fresh synthetic RAW files."""

import os
from pathlib import Path
import subprocess
import sys
from threading import Event

import pytest

from opendisk import gpt_snapshot as gps, image
from test_gpt_repair import sample
from test_gpt_repair_gui import window
from test_gpt_snapshot import blank, fixture

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows local snapshots")


def select(frame, path, n):
    frame.disks = [image.inspect(path, n), image.inspect(path, n)]
    frame.sources.rebuild()
    frame.select(0)


@pytest.mark.parametrize("n", [512, 4096])
def test_snapshot_dialog(window, tmp_path, monkeypatch, n):
    from opendisk.gpt_snapshot_dialog import SnapshotDialog

    frame, wait = window
    path, snapshot = tmp_path / "local.img", tmp_path / "local.odgpt"
    raw = sample(n, damaged=None)
    path.write_bytes(raw)
    assert not frame.snapshot_btn.IsEnabled()
    select(frame, path, n)
    assert frame.snapshot_btn.IsEnabled()
    frame.directory_index = object()
    frame.export_entries = {1:"preserve"}
    with SnapshotDialog(frame) as dlg:
        frame.repair_dialog = dlg
        dlg.start("save", snapshot)
        wait(lambda: not dlg.pending)
        assert dlg.result["status"] == "saved"
        digest = dlg.result["snapshot_sha256"]
        assert digest in dlg.details.GetValue()
        assert frame.directory_index and frame.export_entries == {1:"preserve"}
        dlg.start("review", snapshot)
        wait(lambda: not dlg.pending)
        assert dlg.result["status"] == "unchanged" and not dlg.commit.IsEnabled()
        assert not dlg.plan
    frame.repair_dialog = None
    damaged = blank(raw, n)
    wait(lambda: frame.output.GetValue())
    path.write_bytes(damaged)
    select(frame, path, n)
    assert frame.snapshot_btn.IsEnabled() and not frame.repair_btn.IsEnabled()
    frame.directory_index = object()
    frame.export_entries = {1:"previous"}
    entered, release = Event(), Event()
    real = gps._apply

    def delayed(*args):
        entered.set()
        assert release.wait(10)
        return real(*args)

    monkeypatch.setattr(gps, "_apply", delayed)
    with SnapshotDialog(frame) as dlg:
        frame.repair_dialog = dlg
        dlg.start("review", snapshot)
        wait(lambda: not dlg.pending)
        assert not dlg.plan and "SHA-256" in dlg.details.GetValue()
        dlg.digest.SetValue(digest)
        dlg.start("review", snapshot)
        wait(lambda: not dlg.pending)
        assert dlg.plan and dlg.plan["backup_path"] in dlg.details.GetValue()
        assert not dlg.commit.IsEnabled() and frame.export_entries
        dlg.submit()
        assert not dlg.pending
        dlg.consent.SetValue(True)
        dlg.update()
        assert dlg.commit.IsEnabled()
        dlg.digest.SetValue("bad")
        assert not dlg.plan and not dlg.commit.IsEnabled()
        dlg.digest.SetValue(digest)
        dlg.start("review", snapshot)
        wait(lambda: not dlg.pending)
        dlg.consent.SetValue(True)
        dlg.update()
        dlg.start("review", tmp_path / "missing.odgpt")
        wait(lambda: not dlg.pending)
        assert not dlg.plan and not dlg.consent.IsChecked()
        dlg.start("review", snapshot)
        wait(lambda: not dlg.pending)
        dlg.consent.SetValue(True)
        dlg.update()
        dlg.submit()
        try:
            wait(lambda: entered.is_set() and not dlg.stop.IsEnabled())
            assert not frame.Close() and not dlg.Close() and not dlg.commit.IsEnabled()
            assert not frame.directory_index and not frame.export_entries
        finally:
            release.set()
        wait(lambda: not dlg.pending)
        assert dlg.result["status"] == "restored" and not dlg.save.IsEnabled()
        assert len(frame.disks) == 1 and frame.disk.gpt_health["mirror_agreement"]
        assert path.read_bytes() == raw and not dlg.commit.IsEnabled()
        wait(lambda: frame.output.GetValue())


def test_cancel_before_first_write(window, tmp_path, monkeypatch):
    from opendisk.gpt_snapshot_dialog import SnapshotDialog

    frame, wait = window
    path, snapshot, _, _ = fixture(tmp_path)
    damaged = sample()
    path.write_bytes(damaged)
    select(frame, path, 512)
    entered = Event()
    real = gps._payload

    def delayed(stream, disk, cancel, progress):
        entered.set()
        assert cancel.wait(5)
        return real(stream, disk, cancel, progress)

    with SnapshotDialog(frame) as dlg:
        frame.repair_dialog = dlg
        dlg.start("review", snapshot)
        wait(lambda: not dlg.pending)
        assert dlg.plan
        monkeypatch.setattr(gps, "_payload", delayed)
        dlg.consent.SetValue(True)
        dlg.update()
        dlg.submit()
        wait(entered.is_set)
        assert dlg.stop.IsEnabled()
        dlg.cancel()
        wait(lambda: not dlg.pending)
        assert not dlg.result and "取消" in dlg.details.GetValue()
        assert set(tmp_path.iterdir()) == {path, snapshot} and path.read_bytes() == damaged
        wait(lambda: frame.output.GetValue())


def test_replaced_path_not_parsed(tmp_path, monkeypatch):
    from opendisk import gpt_repair_dialog as dialog

    path, _, _, _ = fixture(tmp_path)
    disk = image.inspect(path)
    path.rename(tmp_path/"old")
    path.write_bytes(sample())
    monkeypatch.setattr(dialog.partition_map, "open_for_display",
                        lambda *args: pytest.fail("unexpected parse of a new source"))
    result, updated, error, reason = dialog.write_and_reload(disk, lambda: None)
    assert not updated and "另一个文件" in reason


@pytest.mark.parametrize("n", [512, 4096])
def test_snapshot_smoke(tmp_path, n):
    path = tmp_path / "input.img"
    good = sample(n, damaged=None)
    path.write_bytes(good)
    exe = os.getenv("OPENDISK_GUI_EXE")
    root = Path(__file__).resolve().parents[1]
    command = [str(Path(exe).resolve())] if exe else [sys.executable, str(root / "start_gui.py")]
    proc = subprocess.run(
        [*command, "--smoke-test-gpt-snapshot", str(path)], timeout=55,
        capture_output=True, cwd=tmp_path,
    )
    assert proc.returncode == 0, proc.stderr
    assert path.read_bytes() == good and list(tmp_path.iterdir()) == [path]
