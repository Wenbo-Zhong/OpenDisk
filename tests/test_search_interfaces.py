"""Cross-process advanced file queries on synthetic ordinary images."""

import asyncio
import os
import sys
import time

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
import pytest

from opendisk import image, fat
from opendisk.search import FileQuery
from test_index_interfaces import cli, ROOT
from test_search import tree, DAY
from test_scan_index import many

FLAGS = (
    "--parent",
    "/文档",
    "--group",
    "linked",
    "--name",
    "été",
    "--exclude",
    "副本",
    "--extension",
    ".TXT",
    "--max-size",
    4,
    "--modified-from",
    DAY,
    "--modified-to",
    DAY,
    "--sort",
    "modified",
    "--descending",
)
CRITERIA = dict(
    parent="/文档",
    group="linked",
    name="été",
    exclude="副本",
    extension=".TXT",
    max_size=4,
    modified_from=DAY,
    modified_to=DAY,
    sort="modified",
    descending=True,
)


def test_search_cli(tmp_path):
    p = tmp_path / "临时.img"
    tree(p)
    expected = cli(p, *FLAGS)
    (row,) = expected["files"]
    assert (
        row["path"] == "/文档/Été_%报告.Txt"
        and row["modified_source"] == "$STANDARD_INFORMATION"
    )
    assert cli(p, "--details")["files"][1] == row
    assert cli(p, "--parent", "/", "--kind", "directory")["files"][0]["name"] == "文档"
    assert cli(p, "--name", "%", "--parent", "/", "--recursive")["matched"] == 3
    assert "日期" in cli(p, "--modified-from", "2025-02-29", ok=False)
    assert "大小" in cli(p, "--min-size", 8, "--max-size", 7, ok=False)
    assert "未知" in cli(p, "--time-state", "unknown", "--modified-to", DAY, ok=False)


def test_search_mcp(tmp_path):
    p = tmp_path / "一 张.img"
    tree(p)
    idx = tmp_path / "目录树.odix"
    expected = cli(p, *FLAGS, "--save-index", idx)
    expected.pop("index")
    q = tmp_path / "many.img"
    many(q)
    expected_all = cli(q, "--limit", 600, "--sort", "extension", "--descending")[
        "files"
    ]
    original = [f.read_bytes() for f in (p, idx, q)]
    exe = os.getenv("OPENDISK_MCP_EXE")
    args = [] if exe else [str(ROOT / "start_mcp.py")]
    args += ["--image", str(p), "--index", "img-1", "0", str(idx), "--image", str(q)]

    async def run():
        params = StdioServerParameters(
            command=exe or sys.executable, args=args, cwd=tmp_path
        )
        async with (
            stdio_client(params) as (read, write),
            ClientSession(read, write) as client,
        ):
            await client.initialize()

            async def call(tool, reject=False, **kwargs):
                result = await client.call_tool(tool, kwargs)
                assert bool(result.isError) == reject, result.content
                return result.structuredContent

            for saved in (False, True):
                opened = await call("open_scan", source_id="img-1", use_saved=saved)
                key = dict(source_id="img-1", scan_id=opened["scan_id"])
                assert opened["loaded"] == saved
                listing = await call(
                    "list_files", **key, parent="/", kind="directory", group="linked"
                )
                assert listing["files"][0]["path"] == CRITERIA["parent"]
                assert await call("list_files", **key, **CRITERIA) == expected
                missing = await call("list_files", **key, time_state="unknown")
                assert (
                    missing["matched"] == 1 and missing["files"][0]["modified"] is None
                )
                assert (
                    await call(
                        "list_files",
                        **key,
                        parent="/",
                        recursive=True,
                        name="ÉTÉ",
                        min_size=4,
                        extension="TxT",
                        time_state="zoned",
                    )
                )["matched"] == 2
                for bad in [
                    dict(limit=101),
                    dict(sort="size DESC"),
                    dict(name="x" * 257),
                    dict(max_size=0, min_size=5),
                    dict(modified_from="2023-02-29"),
                    dict(time_state="unknown", modified_to=DAY),
                    dict(recursive=True),
                ]:
                    await call("list_files", True, **key, **bad)
                await call("close_scan", **key)
            scan = await call("open_scan", source_id="img-2")
            rows = []
            for i in range(24):
                page = await call(
                    "list_files",
                    source_id="img-2",
                    scan_id=scan["scan_id"],
                    limit=25,
                    skip=i * 25,
                    parent="/",
                    sort="extension",
                    descending=True,
                )
                rows += page["files"]
                assert page["next_skip"] == ((i + 1) * 25 if i < 23 else None)
            assert (
                rows == expected_all and len({r["entry_offset"] for r in rows}) == 600
            )
            await call("close_scan", source_id="img-2", scan_id=scan["scan_id"])

    asyncio.run(asyncio.wait_for(run(), timeout=90))
    assert [f.read_bytes() for f in (p, idx, q)] == original


def test_gui_search(tmp_path, monkeypatch):
    wx = pytest.importorskip("wx")
    from opendisk.gui import Frame, SearchDialog

    app = wx.GetApp() or wx.App(False)
    p = tmp_path / "界面.img"
    tree(p)
    expected = cli(p, *FLAGS)
    original = p.read_bytes()
    errors = []
    monkeypatch.setattr(
        wx, "MessageBox", lambda message, *a, **k: errors.append(message)
    )
    frame = Frame(load_devices=False)

    def wait(check):
        deadline = time.monotonic() + 7
        while not check() and time.monotonic() < deadline:
            app.Yield()
            time.sleep(0.01)
        assert check(), errors

    try:
        frame.disks = [image.inspect(p)]
        frame.sources.rebuild()
        frame.select(0)
        frame.browse_files()
        wait(lambda: frame.search_stop is None)
        scan = frame.directory_index
        assert frame.advanced_btn.IsEnabled()
        assert frame.records.listing.GetItemText(3, 5) == "未知"
        with SearchDialog(frame) as dialog:
            dialog.tree.Expand(dialog.root)
            wait(lambda: not dialog.loading)
            item = dialog.tree.GetFirstChild(dialog.root)[0]
            assert dialog.tree.GetItemText(item) == "文档"
            dialog.tree.SelectItem(item)
            assert dialog.fields["parent"].GetValue() == "/文档"
            dialog.fields["modified_to"].SetValue("2024-02-30")
            dialog.apply()
            assert "日期" in errors.pop()
            dialog.restore(FileQuery(**CRITERIA))
            wx.CallLater(50, dialog.apply)
            assert dialog.ShowModal() == wx.ID_OK
            assert dialog.result == FileQuery(**CRITERIA)
            frame.files(options=dialog.result)
        wait(lambda: frame.search_stop is None)
        assert frame.directory_index is scan and frame.records.rows == expected["files"]
        assert frame.records.listing.GetItemText(0, 5).endswith(" UTC")
        frame.query.SetValue("E\u0301TE\u0301")
        assert frame.records.visible == expected["files"]
        assert not errors
    finally:
        frame.Close()
        app.Yield()
    assert p.read_bytes() == original


def test_gui_more_folders(tmp_path, monkeypatch):
    wx = pytest.importorskip("wx")
    from opendisk.gui import Frame, SearchDialog

    app = wx.GetApp() or wx.App(False)
    p = tmp_path / "folders.img"
    many(p)
    with p.open("r+b") as f:
        for i in range(1, 600, 3):
            f.seek(21 * 512 + i * 32 + 11)
            f.write(b"\x10")
    errors = []
    monkeypatch.setattr(
        wx, "MessageBox", lambda message, *a, **k: errors.append(message)
    )
    frame = Frame(load_devices=False)

    def wait(check):
        deadline = time.monotonic() + 7
        while not check() and time.monotonic() < deadline:
            app.Yield()
            time.sleep(0.01)
        assert check(), errors

    try:
        frame.disks = [image.inspect(p)]
        frame.sources.rebuild()
        frame.select(0)
        frame.browse_files()
        wait(lambda: frame.search_stop is None)
        monkeypatch.setattr(fat.Reader, "records", lambda *_: pytest.fail("rescanned"))
        with SearchDialog(frame) as dialog:
            t = dialog.tree
            t.Expand(dialog.root)
            wait(lambda: not dialog.loading)
            assert t.GetChildrenCount(dialog.root, False) == 101
            more = t.GetLastChild(dialog.root)
            assert t.GetItemData(more) == 100
            dialog.fetch(dialog.root, 100, more)
            wait(lambda: not dialog.loading)
            assert t.GetChildrenCount(dialog.root, False) == 200
        assert not errors
    finally:
        frame.Close()
        app.Yield()
