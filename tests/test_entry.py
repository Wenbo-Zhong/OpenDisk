import json
import subprocess
import sys

import pytest


def test_cli(tmp_path):
    path = tmp_path / "sample.img"
    path.write_bytes(bytes(512) + b"OpenDisk")
    command = [sys.executable, "-X", "utf8", "-m", "opendisk", "image", str(path)]
    assert json.loads(subprocess.check_output(command))["size"] == 520
    assert b"OpenDisk" in subprocess.check_output(command + ["--lba", "1"])
    result = subprocess.run(command + ["--lba", "2"], capture_output=True)
    assert result.returncode != 0 and b"Traceback" not in result.stderr


def test_window(monkeypatch, tmp_path):
    wx = pytest.importorskip("wx")
    from opendisk import gui

    app = wx.GetApp() or wx.App(False)
    monkeypatch.setattr(gui.Frame, "reload", lambda self: None)
    frame = gui.Frame()
    try:
        path = tmp_path / "disk.img"
        path.write_bytes(b"OpenDisk")
        frame.disks = [gui.image.inspect(path)]
        frame.sources.rebuild()
        monkeypatch.setattr(frame, "job", lambda work, callback: callback(work()))
        frame.select(0)
        assert "OpenDisk" in frame.output.GetValue()
        assert not frame.health.IsEnabled()
        assert frame.detect.IsEnabled()
    finally:
        frame.Close()
        app.Yield()
