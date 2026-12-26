"""Exercise the CLI, wx event bindings and real MCP transport on the same ADS image."""

import asyncio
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

from opendisk import image
from opendisk.allocation import assess
from opendisk.catalog import list_streams
from opendisk.preview import preview
from test_ads import ENTRY, sample, named

ROOT = Path(__file__).resolve().parents[1]


def test_partition_interfaces(tmp_path):
    mbr = bytearray(512)
    mbr[510:] = b"\x55\xaa"
    struct.pack_into("<B3xII", mbr, 450, 7, 1, 128)
    original = mbr + sample("free")
    path = tmp_path / "带分区.img"
    path.write_bytes(original)
    disk = image.inspect(path)
    entry = ENTRY + 512
    first = list_streams(disk, entry, 1, limit=1)
    page = list_streams(disk, entry, 1, skip=first["next_skip"], limit=1)
    (item,) = page["streams"]
    key = item["stream_id"]
    expected = preview(disk, entry, 1, file_offset=510, length=4, stream_id=key)
    allocation = assess(disk, entry, 1, stream_id=key)
    assert expected["text"] == "aabb" and expected["next_offset"] == 514
    assert allocation["status"] == "free" and allocation["checked_clusters"] == 2

    def cli(tool, *args):
        return subprocess.run(
            [
                sys.executable,
                "-X",
                "utf8",
                "-m",
                "opendisk",
                tool,
                str(path),
                str(entry),
                "--part",
                "1",
                *map(str, args),
            ],
            capture_output=True,
            timeout=20,
        )

    assert json.loads(cli("streams", "--skip", 1, "--limit", 1).stdout) == page
    assert (
        json.loads(
            cli(
                "preview", "--stream-id", key, "--length", 4, "--file-offset", 510
            ).stdout
        )
        == expected
    )
    assert json.loads(cli("allocation", "--stream-id", key).stdout) == allocation
    bad = cli("preview", "--stream-id", key + 1)
    assert bad.returncode and b"Traceback" not in bad.stderr and not bad.stdout

    async def exercise():
        exe = os.getenv("OPENDISK_MCP_EXE")
        params = StdioServerParameters(
            command=str(Path(exe).resolve()) if exe else sys.executable,
            args=([] if exe else [str(ROOT / "start_mcp.py")]) + ["--image", str(path)],
            cwd=tmp_path,
        )
        async with stdio_client(params) as (reader, writer):
            async with ClientSession(reader, writer) as session:
                await session.initialize()

                async def call(tool, **values):
                    request = {"source_id": "img-1", "entry_offset": entry, "part": 1}
                    return await session.call_tool(tool, {**request, **values})

                a = await call("list_streams", limit=1)
                assert not a.isError and a.structuredContent == first
                b = await call(
                    "list_streams", skip=a.structuredContent["next_skip"], limit=1
                )
                assert b.structuredContent == page
                stream = b.structuredContent["streams"][0]["stream_id"]
                result = await call(
                    "preview_file", stream_id=stream, file_offset=510, length=4
                )
                assert result.structuredContent == expected
                report = await call("check_allocation", stream_id=stream)
                assert report.structuredContent == allocation
                for tool, bad in [
                    ("list_streams", {"source_id": str(path)}),
                    ("list_streams", {"limit": 101}),
                    ("list_streams", {"skip": -1}),
                    ("preview_file", {"stream_id": stream + 1}),
                    ("preview_file", {"stream_id": "Zone.Identifier"}),
                    ("preview_file", {"stream_id": stream, "length": 4097}),
                    (
                        "preview_file",
                        {"stream_id": stream, "file_offset": (64 << 20) + 1},
                    ),
                    ("check_allocation", {"stream_id": stream + 1}),
                ]:
                    assert (await call(tool, **bad)).isError

    asyncio.run(asyncio.wait_for(exercise(), timeout=60))
    assert path.read_bytes() == original


@pytest.mark.parametrize("state", ["free", "conflict"])
def test_gui_ads(tmp_path, state):
    wx = pytest.importorskip("wx")
    from opendisk import gui

    app = wx.GetApp() or wx.App(False)
    frame = gui.Frame(load_devices=False)
    path = tmp_path / "gui.img"
    raw = sample(
        state,
        extras=[named("图层🌊"), named("compressed", flags=1)]
        + [named(str(i), b"other") for i in range(10)],
    )
    path.write_bytes(raw)

    def wait(done):
        deadline = time.monotonic() + 8
        while not done() and time.monotonic() < deadline:
            app.Yield()
            time.sleep(0.01)
        assert done()

    def click(button):
        assert button.IsEnabled()
        button.GetEventHandler().ProcessEvent(
            wx.CommandEvent(wx.EVT_BUTTON.typeId, button.GetId())
        )
        wait(lambda: panel.pending is None)

    def select(i):
        panel.streams.SetSelection(i)
        panel.streams.GetEventHandler().ProcessEvent(
            wx.CommandEvent(wx.EVT_CHOICE.typeId, panel.streams.GetId())
        )

    try:
        frame.disks = [image.inspect(path)]
        frame.sources.rebuild()
        frame.select(0)
        frame.browse_files()
        wait(lambda: frame.records is not None)
        panel = frame.records
        frame.query.SetValue("sample.bin")
        app.Yield()
        click(panel.fetch_streams)
        assert panel.streams.GetCount() == 11 and panel.streams.GetSelection() == 0
        click(panel.fetch_streams)
        assert panel.streams.GetCount() == 13 and not panel.fetch_streams.IsEnabled()
        select(12)
        click(panel.peek)
        assert panel.content.GetValue().endswith("other")
        select(2)
        assert not panel.peek.IsEnabled() and not panel.check.IsEnabled()
        assert "压缩" in panel.content.GetValue()
        select(1)
        panel.file_offset.SetValue("510")
        click(panel.check)
        assert ("空闲 2" if state == "free" else "非空闲 1") in panel.content.GetValue()
        click(panel.peek)
        value = panel.content.GetValue()
        if state == "free":
            assert "图层🌊" in value and "61 61 62 62 62 00" in value
        else:
            assert "分配位图" in value and "61 61 62" not in value
        select(0)
        assert panel.file_offset.GetValue() == "0"
        click(panel.peek)
        assert panel.content.GetValue().endswith("public")
        frame.query.SetValue("报告")
        app.Yield()
        assert panel.streams.GetCount() == 1 and not panel.content.GetValue()
        click(panel.fetch_streams)
        assert "未找到" in panel.content.GetValue()
    finally:
        frame.Close()
        app.Yield()
    assert path.read_bytes() == raw


def test_legacy_windows_pipe(tmp_path):
    path = tmp_path / "streams.img"
    raw = sample("free")
    path.write_bytes(raw)
    disk = image.inspect(path)
    expected = list_streams(disk, ENTRY)
    key = expected["streams"][1]["stream_id"]
    for command, args, result in [
        ("streams", [], expected),
        ("preview", ["--stream-id", str(key)], preview(disk, ENTRY, stream_id=key)),
        ("allocation", ["--stream-id", str(key)], assess(disk, ENTRY, stream_id=key)),
    ]:
        output = subprocess.check_output(
            [sys.executable, "-m", "opendisk", command, str(path), str(ENTRY), *args],
            env={**os.environ, "PYTHONIOENCODING": "gbk:strict"},
            timeout=20,
        )
        assert json.loads(output.decode("gbk")) == result
    assert path.read_bytes() == raw
