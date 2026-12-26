"""Shared byte ranges, no physical devices. Test CLI, real stdio and wx controls."""

import asyncio
from concurrent.futures import CancelledError
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from threading import Event

import anyio
import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from opendisk import deep, picture
from test_deep import PNG, JPEG, gallery, run
from test_discovery import digest, fixture

ROOT = Path(__file__).resolve().parents[1]


def cli(d, *args, code=0):
    proc = subprocess.run(
        [
            sys.executable,
            "-X",
            "utf8",
            "-m",
            "opendisk",
            "deep-scan",
            str(d.path),
            "--start",
            "0",
            "--end",
            str(d.size),
            *map(str, args),
        ],
        cwd=ROOT,
        capture_output=True,
        timeout=45,
    )
    assert proc.returncode == code and b"Traceback" not in proc.stderr, proc.stderr
    if "--progress" in args:
        assert "已读" in proc.stderr.decode()
    return json.loads(proc.stdout) if proc.stdout else None


@pytest.mark.parametrize(
    "args",
    [
        ["--entries", "1", "--confirm", "test"],
        ["--checkpoint", "bad"],
        ["--limit", "101"],
        ["--max-bytes", "0"],
        ["--destination", "no"],
    ],
)
def test_bad_cli(tmp_path, args):
    d = gallery(tmp_path / "img.raw")
    assert cli(d, *args, code=1) is None


def test_cli_confirmation(tmp_path):
    d = gallery(tmp_path / "image.raw")
    h = digest(d.path)
    out = tmp_path / "out"
    out.mkdir()
    page = cli(d, "--max-bytes", 512, "--progress")
    args = [
        "--checkpoint",
        page["checkpoint"],
        "--limit",
        1,
        "--entries",
        510,
        "--destination",
        out,
    ]
    report = cli(d, *args)["export"]
    assert report["counts"]["ready"] == 1 and report["target_checked"]
    assert not list(out.iterdir())
    blocked = cli(d, *args, "--confirm", "bad", code=1)["export"]
    assert blocked["error"] and not list(out.iterdir())
    token = report["confirmation"]
    saved = cli(d, *args, "--confirm", token)["export"]
    assert saved["counts"]["success"] == 1
    file = out / saved["items"][0]["name"]
    assert file.read_bytes() == PNG
    file.write_bytes(b"keep")
    assert cli(d, *args, "--confirm", token, code=1)["export"]["counts"]["skipped"] == 1
    assert file.read_bytes() == b"keep" and digest(d.path) == h


def test_deep_mcp(tmp_path):
    d = gallery(tmp_path / "源.img")
    other = gallery(tmp_path / "同内容.img")
    hashes = [digest(p.path) for p in (d, other)]
    exe = os.getenv("OPENDISK_MCP_EXE")
    args = ([] if exe else [str(ROOT / "start_mcp.py")]) + [
        "--image",
        str(d.path),
        "--image",
        str(other.path),
    ]
    params = StdioServerParameters(
        command=str(Path(exe).resolve()) if exe else sys.executable,
        args=args,
        cwd=tmp_path,
    )
    events = []

    async def progress(done, total, message):
        events.append((done, total, message))

    async def check():
        async with stdio_client(params) as (r, w), ClientSession(r, w) as client:
            await client.initialize()
            tool = next(
                t for t in (await client.list_tools()).tools if t.name == "deep_scan"
            )
            assert (
                tool.annotations.readOnlyHint and not tool.annotations.destructiveHint
            )
            fields = tool.inputSchema["properties"]
            assert set(fields) == {
                "source_id",
                "start",
                "end",
                "max_bytes",
                "limit",
                "checkpoint",
            }
            assert (
                fields["limit"]["maximum"] == 100
                and fields["max_bytes"]["maximum"] == 64 << 20
            )

            async def call(reject=False, **kw):
                payload = dict(source_id="img-1", start=0, end=d.size)
                result = await client.call_tool(
                    "deep_scan", {**payload, **kw}, progress_callback=progress
                )
                assert bool(result.isError) == reject, result.content
                return result.structuredContent

            for bad in [
                dict(max_bytes=511),
                dict(limit=0),
                dict(end=d.size + 1),
                dict(start=-1),
                dict(source_id="img-3"),
                dict(max_bytes=(64 << 20) + 1),
                dict(checkpoint="a" * 200),
                dict(checkpoint="file.raw"),
            ]:
                await call(True, **bad)
            a = await call(max_bytes=512)
            assert a == cli(d, "--max-bytes", 512)
            assert events and any(x[0] == 512 for x in events)
            token = a["checkpoint"]
            assert token and not a["matched"] and str(tmp_path) not in str(a)
            await call(True, source_id="img-2", checkpoint=token)
            await call(True, end=d.size - 1, checkpoint=token)
            b = await call(checkpoint=token, limit=1)
            assert b == cli(d, "--checkpoint", token, "--limit", 1)
            c = await call(checkpoint=b["checkpoint"])
            assert (
                c["complete"]
                and b["candidates"] + c["candidates"] == run(d)["candidates"]
            )
            assert not c["candidates"][-1]["exportable"]
            assert c["candidates"][0]["sha256"] and c["candidates"][0]["size"] == len(
                JPEG
            )
            assert "confirmation" not in str(c)
            assert (
                await client.call_tool("inspect_image", {"source_id": "img-1"})
            ).structuredContent["size"] == d.size

    asyncio.run(asyncio.wait_for(check(), timeout=100))
    assert [digest(p.path) for p in (d, other)] == hashes
    assert set(tmp_path.iterdir()) == {d.path, other.path}


def test_mcp_cancel_drain(tmp_path, monkeypatch):
    from opendisk.mcp_server import create_server
    from mcp.shared.memory import create_connected_server_and_client_session

    d = gallery(tmp_path / "cancel.img")
    started, ended = Event(), Event()
    original = deep.scan

    def held(*args, cancel, **kw):
        started.set()
        try:
            assert cancel.wait(5)
            raise CancelledError()
        finally:
            ended.set()

    async def check():
        server = create_server([d.path])
        monkeypatch.setattr(deep, "scan", held)
        request = dict(source_id="img-1", start=0, end=d.size, max_bytes=512)
        async with anyio.create_task_group() as group:
            group.start_soon(server.call_tool, "deep_scan", request)
            with anyio.fail_after(5):
                while not started.is_set():
                    await anyio.sleep(0.01)
            group.cancel_scope.cancel()
        assert ended.is_set()
        monkeypatch.setattr(deep, "scan", original)
        async with create_connected_server_and_client_session(server) as client:
            assert (await client.call_tool("deep_scan", request)).structuredContent[
                "checkpoint"
            ]

    anyio.run(check)


def test_deep_smoke(tmp_path):
    d = gallery(tmp_path / "gui.img")
    h = digest(d.path)
    proc = subprocess.run(
        [sys.executable, str(ROOT / "start_gui.py"), "--smoke-test-deep", str(d.path)],
        capture_output=True,
        timeout=70,
        cwd=tmp_path,
    )
    assert not proc.returncode and b"Traceback" not in proc.stderr, proc.stderr
    assert digest(d.path) == h and list(tmp_path.iterdir()) == [d.path]


def test_gui_cancel_resume(tmp_path, monkeypatch):
    import wx
    from opendisk.gui import Frame
    from opendisk.deep_dialog import DeepDialog

    d = fixture(tmp_path / "wait.img", PNG)
    app = wx.GetApp() or wx.App(False)
    frame = Frame(load_devices=False)
    original = picture._isolated
    started = Event()

    def held(data, thumbnail, cancel):
        started.set()
        assert cancel.wait(6)
        raise CancelledError()

    def wait(dialog):
        until = time.monotonic() + 12
        while dialog.pending and time.monotonic() < until:
            app.Yield()
            time.sleep(0.01)
        assert not dialog.pending and dialog.task.done()

    try:
        assert not frame.deep_btn.IsEnabled()
        frame.disks = [d]
        frame.sources.rebuild()
        frame.select(0)
        assert frame.deep_btn.IsEnabled()
        with DeepDialog(frame) as dlg:
            monkeypatch.setattr(picture, "_isolated", held)
            dlg.run()
            assert started.wait(3)
            dlg.cancel()
            wait(dlg)
            assert dlg.batch.report["cancelled"] and not dlg.batch.spans
            token = dlg.token.GetValue()
            assert token and dlg.more.IsEnabled()
        monkeypatch.setattr(picture, "_isolated", original)
        with DeepDialog(frame) as new:
            new.token.SetValue(token)
            new.run(True)
            wait(new)
            assert new.batch.report == run(d) and not new.more.IsEnabled()
            new.listing.CheckItem(0, True)
            assert new.save.IsEnabled()
            new.end.SetValue(str(d.size - 1))
            assert not new.save.IsEnabled()
            new.token.SetValue(token)
            new.run(True)
            wait(new)
            assert not new.batch and "检查点" in new.details.GetValue()
        assert frame.directory_index is None
    finally:
        frame.Close()
        app.Yield()
