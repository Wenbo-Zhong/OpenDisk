"""Local CLI review, read-only MCP stdio and wx Windows selection/confirmation."""

import asyncio
from contextlib import closing
import json
import os
import subprocess
import sys
import time
from threading import Event

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from opendisk import catalog, export, index_file
from test_discovery import BASE, lost, digest
from test_export import setup_image, BOTH, FIRST, SECOND
from test_index_interfaces import ROOT


def cli(path, *args, code=0):
    p = subprocess.run(
        [
            sys.executable,
            "-X",
            "utf8",
            "-m",
            "opendisk",
            "export",
            str(path),
            *map(str, args),
        ],
        capture_output=True,
        timeout=35,
        cwd=ROOT,
    )
    assert p.returncode == code and b"Traceback" not in p.stderr, (p.stdout, p.stderr)
    if "--progress" in args:
        assert "已处理" in p.stderr.decode()
    return json.loads(p.stdout) if p.stdout else None


def test_export_cli(tmp_path):
    disk, out = setup_image(tmp_path)
    before = digest(disk.path)
    with closing(catalog.scan(disk)) as session:
        idx = tmp_path / "old.odix"
        index_file.save(session, disk, None, idx)
    idx_hash = digest(idx)
    args = [*BOTH, "--load-index", idx, "--destination", out]
    first = cli(disk.path, *args, "--progress")
    token = first["confirmation"]
    assert token and first["ready_bytes"] == 9 and not list(out.iterdir())
    assert (
        cli(disk.path, *args, "--confirm", "bad", code=1)["counts"]["not_processed"]
        == 2
    )
    assert not list(out.iterdir())
    assert cli(disk.path, *args, "--confirm", token)["counts"]["success"] == 2
    assert (out / "active.bin").read_bytes() == b"12345" and (
        out / "报告.txt"
    ).read_bytes() == b"test"
    assert cli(disk.path, *args, "--confirm", token, code=1)["counts"]["skipped"] == 2
    assert digest(disk.path) == before and digest(idx) == idx_hash


@pytest.mark.parametrize("case", ["dest", "file", "source", "selection"])
def test_cli_token_rejected(tmp_path, case):
    disk, out = setup_image(tmp_path)
    args = [*BOTH, "--destination", out]
    token = cli(disk.path, *args)["confirmation"]
    if case == "dest":
        out.rename(tmp_path / "first")
        out.mkdir()
    if case == "file":
        (out / "active.bin").write_bytes(b"swapped")
    if case == "source":
        raw = disk.path.read_bytes().replace(b"12345", b"abcde")
        disk.path.write_bytes(raw)
    if case == "selection":
        args.pop(0)
    result = cli(disk.path, *args, "--confirm", token, code=1)
    assert result["error"] and not result["counts"]["success"]
    assert [f.read_bytes() for f in out.iterdir()] == (
        [b"swapped"] if case == "file" else []
    )


def test_candidate_cli(tmp_path):
    disk = lost(tmp_path / "lost.img")
    out = tmp_path / "out"
    out.mkdir()
    original = digest(disk.path)
    args = [
        BASE + FIRST,
        "--candidate-offset",
        BASE,
        "--start",
        BASE,
        "--end",
        disk.size,
        "--destination",
        out,
    ]
    r = cli(disk.path, *args)
    assert r["candidate"] and r["confirmation"]
    assert cli(disk.path, *args, "--confirm", r["confirmation"])["exported_bytes"] == 4
    assert (out / "报告.txt").read_bytes() == b"test" and digest(disk.path) == original


def test_export_mcp(tmp_path):
    d, out = setup_image(tmp_path)
    p = tmp_path / "lost.img"
    disk = lost(p)
    idx = tmp_path / "test.odix"
    with closing(catalog.scan(d)) as scan:
        index_file.save(scan, d, None, idx)
    hashes = [digest(f) for f in (d.path, p, idx)]
    expected = cli(d.path, *BOTH)
    assert not expected["target_checked"] and expected["confirmation"] is None
    exe = os.getenv("OPENDISK_MCP_EXE")
    args = [] if exe else [str(ROOT / "start_mcp.py")]
    args += [
        "--image",
        str(d.path),
        "--image",
        str(p),
        "--index",
        "img-1",
        "0",
        str(idx),
    ]

    async def run():
        params = StdioServerParameters(
            command=exe or sys.executable, args=args, cwd=tmp_path
        )
        async with stdio_client(params) as (r, w), ClientSession(r, w) as client:
            await client.initialize()
            tools = {t.name: t for t in (await client.list_tools()).tools}
            tool = tools["preflight_export"]
            assert (
                tool.annotations.readOnlyHint and not tool.annotations.destructiveHint
            )
            assert set(tool.inputSchema["properties"]) == {
                "entry_offsets",
                "source_id",
                "part",
                "scan_id",
            }
            assert not any(
                k in tools for k in ("export", "export_files", "execute_export")
            )
            events = []

            async def tick(i, n, msg):
                events.append((i, n))

            async def call(tool="preflight_export", bad=False, progress=None, **kw):
                result = await client.call_tool(tool, kw, progress_callback=progress)
                assert bool(result.isError) == bad, result.content
                return result.structuredContent

            src = dict(source_id="img-1")
            assert await call(**src, entry_offsets=BOTH, progress=tick) == expected
            assert events[0] == (0, 2) and events[-1] == (2, 2)
            for bad in ([], [-1], ["1"], [True], [1] * 101):
                await call(**src, entry_offsets=bad, bad=True)
            scan = await call("open_scan", **src, use_saved=True)
            key = dict(**src, scan_id=scan["scan_id"])
            assert await call(**key, entry_offsets=BOTH) == expected
            await call("close_scan", **key)
            await call(**key, entry_offsets=BOTH, bad=True)
            other = dict(source_id="img-2")
            found = await call("find_volumes", **other, start=BASE, end=disk.size)
            scan = await call(
                "open_scan",
                **other,
                candidate_id=found["candidates"][0]["candidate_id"],
            )
            key = dict(**other, scan_id=scan["scan_id"])
            r = await call(**key, entry_offsets=[BASE + FIRST, BASE + SECOND, 0])
            assert (
                r["counts"]["ready"] == 2
                and r["counts"]["skipped"] == 1
                and r["candidate"]
            )
            assert r["items"][0]["sha256"] == expected["items"][0]["sha256"]
            await call(**src, scan_id=scan["scan_id"], entry_offsets=BOTH, bad=True)
            await call("close_scan", **key)

    asyncio.run(asyncio.wait_for(run(), timeout=80))
    assert [digest(f) for f in (d.path, p, idx)] == hashes and not list(out.iterdir())


def test_export_gui(tmp_path, monkeypatch):
    wx = pytest.importorskip("wx")
    from opendisk.gui import Frame
    from opendisk.export_dialog import ExportDialog

    app = wx.GetApp() or wx.App(False)
    d, out = setup_image(tmp_path)
    frame = Frame(load_devices=False)
    frame.PAGE_SIZE = 1

    def wait(predicate):
        end = time.monotonic() + 9
        while not predicate() and time.monotonic() < end:
            app.Yield()
            time.sleep(0.02)
        assert predicate()

    def page(n):
        frame.files(skip=n)
        wait(lambda: frame.search_stop is None)
        return frame.records

    try:
        frame.disks = [d]
        frame.sources.rebuild()
        frame.select(0)
        p = page(0)
        p.listing.CheckItem(0, True)
        app.Yield()
        assert not p.checked
        for i in [1, 2]:
            p = page(i)
            p.listing.CheckItem(0, True)
            wait(lambda: len(p.checked) == i)
        p = page(1)
        assert p.listing.IsItemChecked(0) and list(p.checked) == BOTH
        with ExportDialog(p) as dialog:
            dialog.review(out)
            wait(lambda: not dialog.pending)
            assert dialog.plan and not dialog.commit.IsEnabled()
            dialog.submit()
            assert not list(out.iterdir())
            started = Event()
            original = export.execute

            def slow(*args, **kw):
                started.set()
                assert kw["cancel"].wait(6)
                return original(*args, **kw)

            monkeypatch.setattr(export, "execute", slow)
            dialog.consent.SetValue(True)
            dialog.update()
            dialog.submit()
            wait(started.is_set)
            dialog.cancel()
            wait(lambda: not dialog.pending)
            assert dialog.result["cancelled"] and not dialog.commit.IsEnabled()
            assert not list(out.iterdir())
        frame.files(refresh=True)
        wait(lambda: frame.search_stop is None)
        assert not frame.records.checked
    finally:
        frame.Close()
        app.Yield()


def test_export_smoke(tmp_path):
    d, out = setup_image(tmp_path)
    before = digest(d.path)
    p = subprocess.run(
        [
            sys.executable,
            str(ROOT / "start_gui.py"),
            "--smoke-test-export",
            str(d.path),
        ],
        capture_output=True,
        cwd=tmp_path,
        timeout=45,
    )
    assert p.returncode == 0, p.stderr
    assert digest(d.path) == before and not list(out.iterdir())
