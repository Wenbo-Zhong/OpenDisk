"""Source CLI/wx and real MCP stdio, including the frozen build."""

import asyncio
import json
import os
import subprocess
import sys
import time
from threading import Event
from concurrent.futures import CancelledError

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
import pytest

from opendisk import discovery
from test_discovery import BASE, SECOND, digest, lost, fixture
from test_ntfs import sample as ntfs
from test_ads import sample as ads, ENTRY
from test_index_interfaces import ROOT


def cli(path, command, *opts, ok=True, progress=False):
    proc = subprocess.run(
        [
            sys.executable,
            "-X",
            "utf8",
            "-m",
            "opendisk",
            command,
            str(path),
            *map(str, opts),
        ],
        cwd=ROOT,
        capture_output=True,
        timeout=30,
    )
    if not ok:
        assert (
            proc.returncode and not proc.stdout and b"Traceback" not in proc.stderr
        ), proc
        return
    assert proc.returncode == 0, proc.stderr
    assert bool(proc.stderr) == progress
    if progress:
        assert "扫描已读" in proc.stderr.decode()
    return json.loads(proc.stdout)


def test_cli(tmp_path):
    p = tmp_path / "带 空格.img"
    disk = lost(p)
    original = digest(p)
    bounds = ("--start", BASE, "--end", disk.size)
    volume = (*bounds, "--candidate-offset", BASE)
    report = cli(p, "find-volumes", *bounds, "--progress", progress=True)
    assert report == discovery.find_volumes(disk, BASE, disk.size).report
    assert (
        cli(p, "find-volumes", *bounds, "--max-bytes", 512)["next_start"] == BASE + 512
    )
    result = cli(p, "files", *volume, "--kind", "file", "--name", "报告", "--details")
    (row,) = result["files"]
    assert row["entry_offset"] == BASE + 38 * 512 and row["deleted"]
    assert cli(p, "preview", row["entry_offset"], *volume)["text"] == "test"
    assert cli(p, "allocation", row["entry_offset"], *volume)["status"] == "resident"
    assert cli(p, "extents", row["entry_offset"], *volume)["volume_offset"] == BASE
    assert (
        cli(p, "check-image", row["entry_offset"], *volume)["reason"] == "unsupported"
    )
    assert cli(p, "streams", row["entry_offset"], *volume)["matched"] == 0
    for command, args in [
        ("find-volumes", ("--start", 0)),
        ("find-volumes", ("--end", disk.size)),
        ("files", ("--candidate-offset", BASE)),
        ("files", (*volume, "--part", 1)),
        ("files", (*bounds, "--candidate-offset", BASE + 512)),
        ("files", (*volume, "--save-index", tmp_path / "bad.odix")),
        ("files", (*volume, "--load-index", tmp_path / "bad.odix")),
        ("preview", (SECOND + 26 * 512, *volume)),
    ]:
        cli(p, command, *args, ok=False)
    assert not (tmp_path / "bad.odix").exists() and digest(p) == original


def test_discovery_mcp(tmp_path):
    p = tmp_path / "find.img"
    disk = lost(p)
    q = tmp_path / "overlap.img"
    second = fixture(q, bytes(BASE) + ntfs()[:32768] + ntfs())
    t = tmp_path / "ads.img"
    third = fixture(t, bytes(BASE) + ads("free"))
    hashes = [digest(v) for v in (p, q, t)]
    expected = cli(p, "find-volumes", "--start", BASE, "--end", disk.size)
    listed = cli(
        p,
        "files",
        "--start",
        BASE,
        "--end",
        disk.size,
        "--candidate-offset",
        BASE,
        "--name",
        "报告",
    )
    exe = os.getenv("OPENDISK_MCP_EXE")
    args = [] if exe else [str(ROOT / "start_mcp.py")]
    args += ["--image", str(p), "--image", str(q), "--image", str(t)]

    async def run():
        params = StdioServerParameters(
            command=exe or sys.executable, args=args, cwd=tmp_path
        )
        async with stdio_client(params) as (r, w), ClientSession(r, w) as client:
            await client.initialize()

            async def call(tool, reject=False, progress=None, **kw):
                result = await client.call_tool(tool, kw, progress_callback=progress)
                assert bool(result.isError) == reject, result.content
                return result.structuredContent

            events = []

            async def tick(n, total, message):
                events.append((n, total))

            src = dict(source_id="img-1")
            bounds = dict(**src, start=BASE, end=disk.size)
            layout = await call("inspect_image", **src)
            data = await call("find_volumes", progress=tick, **bounds)
            assert events[0][0] == 0 and events[-1] == (
                disk.size - BASE,
                disk.size - BASE,
            )
            assert data.pop("source_id") == "img-1"
            a, b = [v.pop("candidate_id") for v in data["candidates"]]
            assert data == expected and a != b
            for bad in [
                dict(**src, start=0),
                dict(**src, start=1, end=10),
                dict(**bounds, max_bytes=67109376),
                dict(**bounds, max_bytes=513),
                dict(source_id="img-4", start=0, end=512),
            ]:
                await call("find_volumes", True, **bad)
            overlap = await call(
                "find_volumes", source_id="img-2", start=0, end=second.size
            )
            assert all(
                v["status"] == "conflict" and "candidate_id" not in v
                for v in overlap["candidates"]
            )
            for bad in [
                dict(source_id="img-2", candidate_id=a),
                dict(**src, candidate_id=a, part=1),
                dict(**src, candidate_id=a, use_saved=True),
                dict(**src, candidate_id="a" * 32),
            ]:
                await call("open_scan", True, **bad)
            opened = await call("open_scan", **src, candidate_id=a)
            assert (
                opened["volume_offset"] == BASE
                and opened["volume_size"] == 65536
                and not opened["confirmed"]
            )
            key = dict(**src, scan_id=opened["scan_id"])
            assert await call("list_files", **key, name="报告") == listed
            off = listed["files"][0]["entry_offset"]
            assert (await call("preview_file", **key, entry_offset=off))[
                "text"
            ] == "test"
            assert (await call("file_extents", **key, entry_offset=off))[
                "volume_offset"
            ] == BASE
            assert (await call("check_allocation", **key, entry_offset=off))[
                "status"
            ] == "resident"
            assert (await call("check_image", **key, entry_offset=off))[
                "reason"
            ] == "unsupported"
            await call("list_files", True, **key, part=1)
            await call("preview_file", True, **key, entry_offset=SECOND + 26 * 512)
            other = await call("open_scan", **src, candidate_id=b)
            other_key = dict(**src, scan_id=other["scan_id"])
            assert (await call("list_files", **other_key))["filesystem"] == "exFAT"
            await call("preview_file", True, **other_key, entry_offset=off)
            await call("close_scan", **other_key)
            more = await call("find_volumes", **bounds, max_bytes=512)
            assert (
                more["next_start"] == BASE + 512
                and "candidate_id" not in more["candidates"][0]
            )
            await call("open_scan", True, **src, candidate_id=a)
            assert (await call("list_files", **key))["matched"] == 3
            await call("close_scan", **key)
            await call("list_files", True, **key)
            assert await call("inspect_image", **src) == layout
            third_id = dict(source_id="img-3")
            match = await call("find_volumes", **third_id, start=0, end=third.size)
            opened = await call(
                "open_scan",
                **third_id,
                candidate_id=match["candidates"][0]["candidate_id"],
            )
            session = dict(
                **third_id, scan_id=opened["scan_id"], entry_offset=BASE + ENTRY
            )
            streams = await call("list_streams", **session)
            target = streams["streams"][1]["stream_id"]
            peek = await call(
                "preview_file", **session, stream_id=target, file_offset=513, length=1
            )
            assert peek["hex"] == "62"
            await call("close_scan", **third_id, scan_id=opened["scan_id"])

    asyncio.run(asyncio.wait_for(run(), timeout=95))
    assert [digest(v) for v in (p, q, t)] == hashes


def test_dialog_cancel_and_bounds(tmp_path, monkeypatch):
    wx = pytest.importorskip("wx")
    from opendisk.gui import Frame
    from opendisk.discovery_dialog import DiscoveryDialog

    app = wx.GetApp() or wx.App(False)
    frame = Frame(load_devices=False)
    p = tmp_path / "gui.img"
    d = lost(p)
    original = digest(p)

    def wait(cond):
        end = time.monotonic() + 8
        while not cond() and time.monotonic() < end:
            app.Yield()
            time.sleep(0.02)
        assert cond()

    try:
        assert not frame.lost_btn.IsEnabled()
        frame.disks = [d]
        frame.sources.rebuild()
        frame.select(0)
        assert frame.lost_btn.IsEnabled()
        with DiscoveryDialog(frame) as dialog:
            dialog.start.ChangeValue("1")
            dialog.run()
            assert "对齐" in dialog.status.GetLabel() and not dialog.browse.IsEnabled()
            dialog.start.ChangeValue(str(BASE))
            dialog.budget.ChangeValue("65536")
            dialog.run()
            wait(lambda: not dialog.pending)
            assert dialog.more.IsEnabled() and dialog.browse.IsEnabled()
            dialog.resume(None)
            wait(lambda: not dialog.pending)
            assert dialog.listing.GetItemText(0, 3) == "exFAT"
            dialog.end.SetValue(str(SECOND + 10))
            assert not dialog.browse.IsEnabled() and not dialog.batch
            dialog.end.SetValue(str(d.size))
            started = Event()

            def slow(disk, start, end, *, max_bytes, cancel, progress):
                started.set()
                assert cancel.wait(5)
                raise CancelledError()

            monkeypatch.setattr(discovery, "find_volumes", slow)
            dialog.run()
            wait(started.is_set)
            dialog.cancel()
            wait(lambda: not dialog.pending)
            assert "取消" in dialog.status.GetLabel() and not dialog.batch
        assert frame.candidate is None and frame.disk is d and not frame.directory_index
    finally:
        frame.Close()
        app.Yield()
    assert digest(p) == original


def test_discovery_smoke(tmp_path):
    p = tmp_path / "gui.img"
    lost(p)
    before = digest(p)
    result = subprocess.run(
        [sys.executable, str(ROOT / "start_gui.py"), "--smoke-test-discovery", str(p)],
        cwd=tmp_path,
        timeout=38,
        capture_output=True,
    )
    assert result.returncode == 0, result.stderr
    assert digest(p) == before
