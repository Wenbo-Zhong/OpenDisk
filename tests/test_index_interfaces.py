"""Cross-process directory indexes through wx, CLI and MCP stdio."""

import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
from threading import Event
import time

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
import pytest

from opendisk import fat, image
from opendisk.client_config import client_config
from test_fat import sample
from test_scan_index import many

ROOT = Path(__file__).resolve().parents[1]


def cli(path, *args, ok=True):
    result = subprocess.run(
        [
            sys.executable,
            "-X",
            "utf8",
            "-m",
            "opendisk",
            "files",
            str(path),
            *map(str, args),
        ],
        capture_output=True,
        timeout=30,
    )
    if ok:
        assert result.returncode == 0, result.stderr
        assert not result.stderr
        return json.loads(result.stdout)
    assert (
        result.returncode != 0
        and not result.stdout
        and b"Traceback" not in result.stderr
    )
    return result.stderr.decode()


def test_index_cli(tmp_path):
    path = tmp_path / "有 空格.img"
    idx = tmp_path / "新文件.odix"
    many(path)
    original = path.read_bytes()
    first = cli(path, "--deleted", "--limit", 20, "--save-index", idx)
    assert first["matched"] == 200 and first["index"]["records"] == 600
    assert first["next_skip"] == 20 and not first["index"]["loaded"]
    page = cli(path, "--load-index", idx, "--skip", 500, "--limit", 100)
    assert page["index"]["loaded"] and page["index"]["fingerprint_seconds"] >= 0
    page.pop("index")
    assert page == cli(path, "--skip", 500, "--limit", 100)
    assert "已存在" in cli(path, "--save-index", idx, ok=False)
    assert "不匹配" in cli(path, "--load-index", idx, "--sector", 4096, ok=False)
    cli(path, "--load-index", idx, "--save-index", idx, ok=False)
    cli(path, "--skip", -1, ok=False)
    assert path.read_bytes() == original


def test_index_mcp(tmp_path):
    path = tmp_path / "带分区.img"
    idx = tmp_path / "跨进程.odix"
    sample(path, partition=True)
    other = tmp_path / "many.img"
    many(other)
    originals = [p.read_bytes() for p in (path, other)]
    expected = cli(path, "--part", 1, "--save-index", idx, "--limit", 1)
    expected.pop("index")
    saved = idx.read_bytes()
    args = json.loads(client_config(image.inspect(path), index_path=idx, part=1))[
        "mcpServers"
    ]["opendisk"]["args"]
    assert args[-4:] == ["--index", "img-1", "1", str(idx)]
    exe = os.getenv("OPENDISK_MCP_EXE")
    if exe:
        args = args[1:]
    command = str(Path(exe).resolve()) if exe else sys.executable

    async def run(old=None):
        params = StdioServerParameters(
            command=command, args=args + ["--image", str(other)], cwd=tmp_path
        )
        async with (
            stdio_client(params) as (read, write),
            ClientSession(read, write) as session,
        ):
            await session.initialize()

            async def call(tool, reject=False, **kw):
                result = await session.call_tool(tool, kw)
                assert bool(result.isError) == reject, result.content
                return result.structuredContent

            sources = await call("list_sources")
            assert sources["images"][0]["saved_indexes"] == [{"part": 1}]
            assert str(idx) not in str(sources)
            a = dict(source_id="img-1", part=1)
            b = dict(source_id="img-2")
            disk = await call("open_scan", **a, use_saved=True)
            assert disk["loaded"] and disk["records"] == 3
            key = disk["scan_id"]
            assert await call("list_files", **a, scan_id=key, limit=1) == expected
            if old:
                assert old != key
                await call("list_files", True, **a, scan_id=old)
                return
            await call("open_scan", True, **b, use_saved=True)
            await call("open_scan", True, source_id="img-1", use_saved=True)
            await call("list_files", True, **b, scan_id=key)
            await call("list_files", True, source_id="img-1", scan_id=key)
            await call("list_files", True, **a, scan_id=key, limit=101)
            await call("close_scan", True, **b, scan_id=key)
            fresh = await call("open_scan", **b)
            assert not fresh["loaded"] and fresh["records"] == 600
            scan = dict(**b, scan_id=fresh["scan_id"])
            sizes = []
            for start in range(0, 250, 25):
                page = await call("list_files", **scan, skip=start, limit=25)
                sizes.extend(item["size"] for item in page["files"])
            assert sizes == list(range(250))
            assert (await call("list_files", **scan, deleted_only=True, min_size=300))[
                "matched"
            ] == 100
            for _ in range(2):
                await call("open_scan", **a)
            await call("open_scan", True, **a)
            assert (await call("close_scan", **a, scan_id=key))["closed"]
            await call("list_files", True, **a, scan_id=key)
            assert (await call("open_scan", **a))["records"] == 3
            await call("close_scan", **scan)
            # Changing a disposable fixture must invalidate an active scan.
            changed = await call("open_scan", **b)
            other.write_bytes(b"changed")
            await call("list_files", True, **b, scan_id=changed["scan_id"])
            other.write_bytes(originals[1])
            return key

    async def check():
        key = await run()
        await run(key)

    asyncio.run(asyncio.wait_for(check(), timeout=100))
    assert [
        p.read_bytes() for p in (path, other)
    ] == originals and idx.read_bytes() == saved


def test_gui_index(tmp_path, monkeypatch):
    wx = pytest.importorskip("wx")
    from opendisk import gui

    app = wx.GetApp() or wx.App(False)
    frame = gui.Frame(load_devices=False)
    path = tmp_path / "多页.img"
    idx = tmp_path / "shared.odix"
    many(path)
    original = path.read_bytes()
    calls = []
    errors = []
    slow = Event()
    started = Event()
    finished = Event()
    base = fat.Reader.records

    def count(reader):
        calls.append(1)
        if slow.is_set():
            started.set()
            assert reader.cancel.wait(5)
            finished.set()
        yield from base(reader)

    monkeypatch.setattr(fat.Reader, "records", count)
    monkeypatch.setattr(
        wx, "MessageBox", lambda message, *a, **kw: errors.append(message)
    )

    def wait(test):
        deadline = time.monotonic() + 8
        while not test() and time.monotonic() < deadline:
            app.Yield()
            time.sleep(0.01)
        assert test(), errors

    def click(button):
        assert button.IsEnabled()
        button.GetEventHandler().ProcessEvent(
            wx.CommandEvent(wx.EVT_BUTTON.typeId, button.GetId())
        )

    def ready():
        return frame.search_stop is None

    try:
        frame.disks = [image.inspect(path)]
        frame.sources.rebuild()
        frame.select(0)
        frame.browse_files()
        wait(ready)
        assert len(frame.records.visible) == 500
        click(frame.next_btn)
        wait(ready)
        assert (
            frame.records.visible[0]["size"] == 500 and not frame.next_btn.IsEnabled()
        )
        click(frame.prev_btn)
        wait(ready)
        frame.minimum.SetValue("500")
        frame.query.SetValue("txt")
        click(frame.read_btn)
        wait(ready)
        assert frame.records.total == 100 and calls == [1]
        frame.save_index(idx)
        wait(ready)
        assert idx.is_file() and frame.index_path == str(idx)
        saved = idx.read_bytes()
        click(frame.release_btn)
        assert frame.directory_index is None and frame.records is None
        frame.minimum.Clear()
        frame.load_index(idx)
        wait(ready)
        assert (
            frame.directory_index.loaded and frame.records.total == 600 and calls == [1]
        )
        restored = frame.directory_index
        broken = tmp_path / "broken.odix"
        broken.write_bytes(saved[:100])
        frame.load_index(broken)
        wait(ready)
        assert len(errors) == 1 and "损坏" in errors[0]
        assert frame.directory_index is restored
        slow.set()
        click(frame.rescan_btn)
        wait(started.is_set)
        click(frame.file_cancel)
        wait(finished.is_set)
        assert frame.directory_index is restored
        frame.select(0)
        assert frame.directory_index is None and not frame.save_btn.IsEnabled()
    finally:
        frame.Close()
        app.Yield()
    assert path.read_bytes() == original
    assert cli(path, "--load-index", idx)["matched"] == 600
