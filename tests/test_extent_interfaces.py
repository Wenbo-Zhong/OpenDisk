"""Cross-entry verification on a partitioned RAW file and a bound .odix."""

import asyncio
from contextlib import closing
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import time

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
import pytest

from opendisk import catalog, image, index_file
from opendisk.extents import file_extents
from test_ads import ENTRY, sample as ads
from test_preview import fragmented_exfat
from test_fat_backend import formatted

ROOT = Path(__file__).resolve().parents[1]


def partition(tmp_path, state="free"):
    raw = bytearray(4096) + ads(state)
    raw[510:512] = b"\x55\xaa"
    struct.pack_into("<B3xII", raw, 450, 7, 1, 16)
    path = tmp_path / "有分区.img"
    path.write_bytes(raw)
    disk = image.inspect(path, 4096)
    assert len(disk.parts) == 1
    idx = tmp_path / "目录.odix"
    with closing(catalog.scan(disk, 1)) as scan:
        index_file.save(scan, disk, 1, idx)
    entry = 4096 + ENTRY
    stream = catalog.list_streams(disk, entry, 1)["streams"][1]["stream_id"]
    return disk, idx, entry, stream, raw


def test_extent_cli(tmp_path):
    d, idx, entry, stream, raw = partition(tmp_path)
    cmd = [
        sys.executable,
        "-X",
        "utf8",
        "-m",
        "opendisk",
        "extents",
        str(d.path),
        str(entry),
        "--part",
        "1",
        "--sector",
        "4096",
        "--load-index",
        str(idx),
        "--stream-id",
        str(stream),
    ]
    first = json.loads(
        subprocess.check_output(cmd + ["--file-offset", "513", "--limit", "1"])
    )
    assert first == file_extents(
        d, entry, 1, stream_id=stream, file_offset=513, limit=1
    )
    assert first["location"] == dict(
        file_offset=513,
        index=1,
        kind="data",
        image_offset=4096 + 90 * 512 + 1,
        lba=12,
        within_sector=1025,
        can_jump=True,
    )
    last = json.loads(
        subprocess.check_output(cmd + ["--skip", str(first["next_skip"])])
    )
    assert last["extents"][0]["kind"] == "logical_zero" and last["next_skip"] is None
    for invalid in (
        ["--limit", "101"],
        ["--file-offset", "520"],
        ["--stream-id", "1"],
        ["--part", "2"],
    ):
        p = subprocess.run(cmd + invalid, capture_output=True, timeout=15)
        assert p.returncode and not p.stdout and b"Traceback" not in p.stderr
    assert d.path.read_bytes() == raw


def test_extent_mcp(tmp_path):
    d, idx, entry, stream, raw = partition(tmp_path)
    ex = tmp_path / "ex.img"
    ex.write_bytes(fragmented_exfat())
    fat, cluster = formatted(tmp_path / "fat.img", 16)
    fat_entry = catalog.catalog(fat)["files"][0]["entry_offset"]
    exe = os.getenv("OPENDISK_MCP_EXE")
    params = StdioServerParameters(
        command=str(Path(exe).resolve()) if exe else sys.executable,
        args=([] if exe else [str(ROOT / "start_mcp.py")])
        + [
            "--sector",
            "4096",
            "--image",
            str(d.path),
            "--image",
            str(ex),
            "--image",
            str(fat.path),
            "--index",
            "img-1",
            "1",
            str(idx),
        ],
        cwd=tmp_path,
    )

    async def run():
        async with stdio_client(params) as (r, w), ClientSession(r, w) as client:
            await client.initialize()

            async def call(tool, **kwargs):
                reply = await client.call_tool(tool, kwargs)
                assert not reply.isError, reply.content
                return reply.structuredContent

            source = dict(source_id="img-1", part=1)
            key = (await call("open_scan", **source, use_saved=True))["scan_id"]
            query = dict(**source, entry_offset=entry, scan_id=key, stream_id=stream)
            first = await call("file_extents", **query, file_offset=513, limit=1)
            assert first == file_extents(
                d, entry, 1, file_offset=513, stream_id=stream, limit=1
            )
            loc = first["location"]
            dump = await call("read_sector", source_id="img-1", lba=loc["lba"])
            assert dump["offset"] + loc["within_sector"] == loc["image_offset"]
            assert dump["dump"].splitlines()[64].split()[2] == "62"
            last = await call("file_extents", **query, skip=first["next_skip"])
            assert last["extents"][0]["lba"] is None
            other = await call("file_extents", source_id="img-2", entry_offset=26 * 512)
            assert other == file_extents(image.inspect(ex, 4096), 26 * 512)
            tsk = await call(
                "file_extents",
                source_id="img-3",
                entry_offset=fat_entry,
                file_offset=cluster,
            )
            assert tsk == file_extents(
                image.inspect(fat.path, 4096), fat_entry, file_offset=cluster
            )
            for invalid in [
                dict(source_id="img-2"),
                dict(part=2),
                dict(stream_id=65536),
                dict(limit=101),
                dict(file_offset=520),
                dict(entry_offset=entry + 1),
            ]:
                assert (
                    await client.call_tool("file_extents", {**query, **invalid})
                ).isError
            await call("close_scan", **source, scan_id=key)
            assert (await client.call_tool("file_extents", query)).isError

    asyncio.run(asyncio.wait_for(run(), timeout=65))
    assert d.path.read_bytes() == raw


@pytest.mark.parametrize("state", ["free", "conflict"])
def test_extent_gui(tmp_path, state, monkeypatch):
    wx = pytest.importorskip("wx")
    from opendisk import gui, extent_dialog

    app = wx.GetApp() or wx.App(False)
    frame = gui.Frame(load_devices=False)
    frame.SetPosition((-32000, -32000))
    d, idx, entry, stream, raw = partition(tmp_path, state)
    monkeypatch.setattr(extent_dialog.ExtentDialog, "PAGE", 1)

    def wait(cond):
        deadline = time.monotonic() + 10
        while not cond() and time.monotonic() < deadline:
            app.Yield()
            time.sleep(0.01)
        assert cond()

    def click(btn):
        assert btn.IsEnabled()
        btn.GetEventHandler().ProcessEvent(
            wx.CommandEvent(wx.EVT_BUTTON.typeId, btn.GetId())
        )

    try:
        frame.disks = [d]
        frame.sources.rebuild()
        frame.select(0, 0)
        frame.query.SetValue("sample.bin")
        frame.load_index(idx)
        wait(lambda: frame.records is not None)
        panel = frame.records
        assert (
            frame.directory_index.loaded and panel.visible[0]["entry_offset"] == entry
        )
        click(panel.fetch_streams)
        wait(lambda: panel.pending is None)
        panel.streams.SetSelection(2)
        panel.change_stream(None)
        errors = []
        actions = []
        deadline = time.monotonic() + 12

        def drive():
            dialog = panel.extent_dialog
            if not dialog or dialog.target is not None:
                return
            try:
                assert time.monotonic() < deadline
                if dialog.pending:
                    wx.CallLater(10, drive)
                    return
                assert dialog.result, dialog.message.GetLabel()
                key = len(actions)
                actions.append(key)
                if key == 0:
                    assert dialog.result == file_extents(
                        d, entry, 1, stream_id=stream, file_offset=0, limit=1
                    )
                    assert dialog.go.IsEnabled() == (state == "free")
                    assert len(list(dialog.strip.spans())) == (
                        1 if state == "free" else 0
                    )
                    assert dialog.strip.GetSize().width > 0
                    click(dialog.forward)
                elif key == 1:
                    assert dialog.result["extents"][0]["lba"] == (
                        12 if state == "free" else None
                    )
                    click(dialog.forward)
                elif key == 2:
                    assert not list(dialog.strip.spans())
                    assert (
                        not dialog.go.IsEnabled()
                        and "逻辑零" in dialog.message.GetLabel()
                    )
                    click(dialog.previous)
                elif key == 3:
                    dialog.offset.SetValue("513")
                    click(dialog.find)
                elif key == 4:
                    assert dialog.go.IsEnabled() == (state == "free")
                    if state == "conflict":
                        dialog.EndModal(wx.ID_CANCEL)
                        return
                    click(dialog.go)
                else:
                    pytest.fail(f"jump failed: {dialog.message.GetLabel()}")
                wx.CallLater(10, drive)
            except BaseException as exc:
                errors.append(exc)
                if dialog and dialog.IsModal():
                    dialog.EndModal(wx.ID_CANCEL)

        wx.CallLater(100, drive)
        click(panel.extent_btn)
        if errors:
            raise errors[0]
        assert len(actions) == 5
        if state == "free":
            wait(lambda: frame.output.GetStringSelection() == "62")
            assert frame.lba == 12 and frame.tabs.GetSelection() == 2
            assert "1025" in frame.GetStatusBar().GetStatusText()
            click(panel.go)
            wait(
                lambda: frame.lba == entry // 4096
                and frame.output.GetStringSelection() == "46"
            )
        else:
            assert frame.tabs.GetSelection() == 1
    finally:
        frame.Close()
        app.Yield()
    assert d.path.read_bytes() == raw
