"""Source CLI, real stdio transport (also frozen) and wx on the same synthetic data."""

import asyncio
from concurrent.futures import CancelledError
from contextlib import closing
import json
import os
from pathlib import Path
import subprocess
import sys
from threading import Event
import time

import anyio
import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from opendisk import catalog, index_file, wizard
from test_discovery import BASE, lost, fixture, digest
from test_export import FIRST, SECOND
from test_ntfs import sample
from test_scan_index import many

ROOT = Path(__file__).resolve().parents[1]


def cli(scenario, disk, *args, fail=False):
    proc = subprocess.run(
        [
            sys.executable,
            "-X",
            "utf8",
            "-m",
            "opendisk",
            "wizard",
            scenario,
            str(disk.path),
            *map(str, args),
        ],
        cwd=ROOT,
        capture_output=True,
        timeout=25,
    )
    assert b"Traceback" not in proc.stderr, proc.stderr
    if fail:
        assert proc.returncode != 0 and not proc.stdout
        return
    assert proc.returncode == 0, proc.stderr
    if "--progress" in args:
        assert proc.stderr
    return json.loads(proc.stdout)


@pytest.mark.parametrize(
    "scenario,args",
    [
        ("lost", []),
        ("lost", ["--start", 0]),
        ("lost", ["--start", 0, "--end", 1024, "--entries", FIRST]),
        ("lost", ["--start", 0, "--end", 1024, "--candidate-offset", 2]),
        ("deleted", ["--candidate-offset", 0]),
        ("damaged", ["--start", 1]),
        ("deleted", ["--preview", SECOND]),
        ("deleted", ["--destination", "folder"]),
        ("deleted", ["--entries", FIRST, "--confirm", "yes"]),
        ("deleted", ["--entries", FIRST, FIRST]),
        ("deleted", ["--all-files"]),
    ],
)
def test_invalid_cli(tmp_path, scenario, args):
    disk = fixture(tmp_path / "盘.img", sample())
    before = digest(disk.path)
    cli(scenario, disk, *args, fail=True)
    assert digest(disk.path) == before


def test_wizard_mcp(tmp_path):
    disk = fixture(tmp_path / "document.img", sample(True))
    index = tmp_path / "saved.odix"
    with closing(catalog.scan(disk)) as scan:
        index_file.save(scan, disk, None, index)
    two = lost(tmp_path / "two.img")
    before = {p: digest(p) for p in (disk.path, index, two.path)}
    exe = os.getenv("OPENDISK_MCP_EXE")
    args = [] if exe else [str(ROOT / "start_mcp.py")]
    args += [
        "--image",
        str(disk.path),
        "--image",
        str(two.path),
        "--index",
        "img-1",
        "0",
        str(index),
    ]
    params = StdioServerParameters(
        command=str(Path(exe).resolve()) if exe else sys.executable,
        args=args,
        cwd=tmp_path,
    )
    tool = "recovery_wizard"

    async def run():
        async with stdio_client(params) as (r, w), ClientSession(r, w) as client:
            await client.initialize()
            tools = {t.name: t for t in (await client.list_tools()).tools}
            assert tools[tool].annotations.readOnlyHint
            schema = tools[tool].inputSchema["properties"]
            assert (
                not {"destination", "path", "confirm", "command", "device"}
                & schema.keys()
            )
            assert (
                schema["limit"]["maximum"] == 100
                and schema["length"]["maximum"] == 4096
            )
            events = []

            async def progress(n, total, message):
                events.append((n, total, message))

            async def call(name=tool, source="img-1", reject=False, **kw):
                response = await client.call_tool(
                    name, dict(source_id=source, **kw), progress_callback=progress
                )
                assert bool(response.isError) == reject, (name, kw, response.content)
                return response.structuredContent

            sid = (await call("open_scan", use_saved=True))["scan_id"]
            for scenario in ("deleted", "damaged"):
                data = await call(
                    scenario=scenario,
                    scan_id=sid,
                    preview_offset=FIRST,
                    length=3,
                    entries=[FIRST],
                )
                assert data == cli(
                    scenario,
                    disk,
                    "--load-index",
                    index,
                    "--preview",
                    FIRST,
                    "--length",
                    3,
                    "--entries",
                    FIRST,
                    "--progress",
                )
                assert data == wizard.guide(
                    disk,
                    wizard.Request(
                        scenario, preview_offset=FIRST, length=3, entries=(FIRST,)
                    ),
                )
                assert (
                    data["preview"]["text"] == "tes" and data["listing"]["matched"] == 1
                )
                assert (
                    data["checklist"]["confirmation"] is None
                    and not data["checklist"]["target_checked"]
                )
                assert str(tmp_path) not in str(data)
            assert events and any("清单" in str(event) for event in events)
            assert (await call(scenario="damaged", all_files=True, limit=1))["listing"][
                "next_skip"
            ] == 1
            assert (await call(scenario="damaged", all_files=True, skip=1))["listing"][
                "files"
            ][0]["entry_offset"] == SECOND
            for bad in [
                dict(entries=[SECOND]),
                dict(entries=[True]),
                dict(entries=[FIRST, FIRST]),
                dict(limit=101),
                dict(entries=[]),
                dict(all_files=True),
                dict(start=0),
                dict(preview_offset=FIRST, length=4097),
            ]:
                await call(scenario="deleted", reject=True, **bad)
            await call(scenario="deleted", source="img-2", scan_id=sid, reject=True)
            await call(scenario="lost", scan_id=sid, reject=True)
            await call("close_scan", scan_id=sid)
            await call(scenario="damaged", scan_id=sid, reject=True)
            await call(scenario="lost", reject=True)
            q = dict(source="img-2", scenario="lost")
            found = await call(**q, start=BASE, end=two.size)
            assert found["browsable"] == 2 and found["stage"] == "candidates"
            first = found["discovery"]["candidates"][0]
            assert first["offset"] == BASE and first["can_browse"]
            token = first["candidate_id"]
            await call("open_scan", candidate_id=token, reject=True)
            scope = (await call("open_scan", source="img-2", candidate_id=token))[
                "scan_id"
            ]
            await call(**q, scan_id=scope, start=BASE, end=two.size, reject=True)
            await call(scenario="deleted", source="img-2", scan_id=scope, reject=True)
            await call(**q, scan_id=scope, entries=[FIRST], reject=True)
            offset = BASE + FIRST
            result = await call(
                **q, scan_id=scope, preview_offset=offset, entries=[offset]
            )
            opts = ["--start", BASE, "--end", two.size]
            assert result == cli(
                "lost",
                two,
                *opts,
                "--candidate-offset",
                BASE,
                "--preview",
                offset,
                "--entries",
                offset,
            )
            assert result["candidate"] and result["checklist"]["ready_bytes"] == 4
            assert result["listing"] == await call(
                "list_files", source="img-2", scan_id=scope, kind="file", details=True
            )
            await call("close_scan", source="img-2", scan_id=scope)
            await call(**q, scan_id=scope, reject=True)
            found["discovery"].pop("source_id")
            for row in found["discovery"]["candidates"]:
                row.pop("candidate_id")
            assert found == cli("lost", two, *opts)
            tiny = await call(**q, start=0, end=two.size, max_bytes=512)
            assert tiny["next_actions"] == ["continue_search"]
            await call("open_scan", source="img-2", candidate_id=token, reject=True)

    asyncio.run(asyncio.wait_for(run(), timeout=75))
    assert all(digest(p) == h for p, h in before.items())


def test_cancel_mcp_reader(tmp_path, monkeypatch):
    from mcp.shared.memory import create_connected_server_and_client_session
    from opendisk.mcp_server import create_server

    d = fixture(tmp_path / "cancel.img", sample())
    started, ended = Event(), Event()
    original = catalog.scan

    def held(*args, cancel, **kwargs):
        started.set()
        try:
            assert cancel.wait(5)
            raise CancelledError
        finally:
            ended.set()

    async def run():
        server = create_server([d.path])
        monkeypatch.setattr(catalog, "scan", held)
        request = {"source_id": "img-1", "scenario": "damaged"}
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(server.call_tool, "recovery_wizard", request)
            with anyio.fail_after(5):
                while not started.is_set():
                    await anyio.sleep(0.01)
            tasks.cancel_scope.cancel()
        assert ended.is_set()
        monkeypatch.setattr(catalog, "scan", original)
        async with create_connected_server_and_client_session(server) as client:
            retry = await client.call_tool("recovery_wizard", request)
            assert (
                not retry.isError and retry.structuredContent["listing"]["matched"] == 2
            )

    anyio.run(run)


@pytest.mark.parametrize("scenario", ["deleted", "damaged", "lost"])
def test_real_wizard_window(tmp_path, scenario):
    p = tmp_path / "gui.img"
    d = lost(p) if scenario == "lost" else fixture(p, sample(scenario == "damaged"))
    before = digest(d.path)
    proc = subprocess.run(
        [
            sys.executable,
            str(ROOT / "start_gui.py"),
            "--smoke-test-wizard",
            scenario,
            str(p),
        ],
        capture_output=True,
        timeout=40,
        cwd=tmp_path,
    )
    assert proc.returncode == 0 and b"Traceback" not in proc.stderr, proc.stderr
    assert digest(d.path) == before and list(tmp_path.iterdir()) == [p]


def test_gui_cancel(tmp_path, monkeypatch):
    import wx
    from opendisk.gui import Frame
    from opendisk.wizard_dialog import RecoveryDialog

    app = wx.GetApp() or wx.App(False)
    frame = Frame(load_devices=False)
    frame.disks = [fixture(tmp_path / "source.img", sample())]
    frame.sources.rebuild()
    frame.select(0)
    started, done = Event(), Event()

    def held(disk, part, *, cancel, progress):
        started.set()
        try:
            assert cancel.wait(5)
            raise CancelledError
        finally:
            done.set()

    monkeypatch.setattr(catalog, "scan", held)
    try:
        with RecoveryDialog(frame) as d:

            def drive():
                d.advance()
                started.wait(3)
                d.dismiss()

            wx.CallLater(60, drive)
            assert d.ShowModal() == wx.ID_CANCEL
            assert done.is_set() and d.pending is None and not d.scan and d.task.done()
            assert not frame.directory_index and not frame.pool.pending
    finally:
        frame.Close()
        app.Yield()


def test_cancel_queued_reader():
    from opendisk.jobs import Scheduler

    pool = Scheduler(1)
    started = Event()
    release = Event()
    try:
        first = pool.submit(lambda: (started.set(), release.wait(5)), ["source"])
        assert started.wait(2)
        queued = pool.submit(
            lambda: pytest.fail("cancelled reader started"), ["source"]
        )
        assert queued.cancel() and not pool.pending
        release.set()
        first.result(2)
    finally:
        release.set()
        pool.shutdown()


def test_wizard_export_handoff(tmp_path, monkeypatch):
    import wx
    from opendisk.gui import Frame
    from opendisk.wizard_dialog import RecoveryDialog, ExportDialog

    app = wx.GetApp() or wx.App(False)
    frame = Frame(load_devices=False)
    d = fixture(tmp_path / "handoff.img", sample())
    frame.disks = [d]
    frame.sources.rebuild()
    frame.select(0)
    out = tmp_path / "out"
    out.mkdir()
    before = digest(d.path)

    def wait(dialog):
        deadline = time.monotonic() + 8
        while dialog.pending and time.monotonic() < deadline:
            app.Yield()
            time.sleep(0.01)
        assert not dialog.pending

    try:
        with RecoveryDialog(frame) as dialog:
            dialog.advance()
            wait(dialog)
            dialog.offset.ChangeValue("1")
            dialog.length.SetValue(2)
            dialog.peek()
            wait(dialog)
            assert dialog.content.GetValue().endswith("es") and dialog.more.IsEnabled()
            dialog.more.GetEventHandler().ProcessEvent(
                wx.CommandEvent(wx.EVT_BUTTON.typeId, dialog.more.Id)
            )
            wait(dialog)
            assert (
                dialog.content.GetValue().endswith("t") and not dialog.more.IsEnabled()
            )
            dialog.listing.CheckItem(0, True)
            app.Yield()
            dialog.advance()
            wait(dialog)
            assert dialog.result["checklist"]["counts"]["ready"] == 1

            def review(local):
                assert local.entries == [FIRST] and local.scan is dialog.scan
                local.review(out)
                wait(local)
                assert not local.commit.IsEnabled() and local.result["target_checked"]
                assert not list(out.iterdir())
                return wx.ID_CANCEL

            monkeypatch.setattr(ExportDialog, "ShowModal", review)
            dialog.advance()
            dialog.previous()
            assert dialog.book.GetSelection() == 1 and list(dialog.checked) == [FIRST]
            dialog.previous()
            assert dialog.scan is None and not frame.directory_index
    finally:
        frame.Close()
        app.Yield()
    assert not list(out.iterdir()) and digest(d.path) == before


def test_gui_reuse_and_scope(tmp_path, monkeypatch):
    import wx
    from opendisk.gui import Frame
    from opendisk.wizard_dialog import RecoveryDialog
    from opendisk import image

    app = wx.GetApp() or wx.App(False)
    frame = Frame(load_devices=False)
    path = tmp_path / "many.img"
    many(path)
    d = image.inspect(path)
    frame.disks = [d]
    frame.sources.rebuild()
    frame.select(0)
    frame.directory_index = catalog.scan(d)
    monkeypatch.setattr(catalog, "scan", lambda *a, **k: pytest.fail("rescanned"))
    try:
        with RecoveryDialog(frame) as dialog:

            def wait():
                deadline = time.monotonic() + 6
                while dialog.pending and time.monotonic() < deadline:
                    app.Yield()
                    time.sleep(0.01)
                assert not dialog.pending

            dialog.advance()
            wait()
            assert (
                dialog.scan is frame.directory_index
                and dialog.result["listing"]["matched"] == 200
            )
            dialog.listing.CheckItem(0, True)
            app.Yield()
            dialog.next_page.GetEventHandler().ProcessEvent(
                wx.CommandEvent(wx.EVT_BUTTON.typeId, dialog.next_page.Id)
            )
            wait()
            assert dialog.request.skip == 25 and len(dialog.checked) == 1
            dialog.listing.CheckItem(1, True)
            app.Yield()
            assert len(dialog.checked) == 2
            dialog.query.SetValue("no match")
            assert not dialog.forward.IsEnabled()
            dialog.apply()
            wait()
            assert (
                not dialog.rows
                and not dialog.checked
                and not dialog.forward.IsEnabled()
            )
            dialog.previous()
            assert (
                dialog.scan is None and frame.directory_index.page(d)["matched"] == 600
            )
    finally:
        frame.Close()
        app.Yield()
