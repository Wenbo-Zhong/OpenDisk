"""Exercise a real client and server over stdio, including the frozen binary."""

import asyncio
import json
import os
import subprocess
from pathlib import Path
import sys
import tomllib
import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from opendisk.client_config import client_config
from opendisk.image import inspect
from test_fat import sample

ROOT = Path(__file__).resolve().parents[1]
TOOLS = {
    "list_sources",
    "list_devices",
    "smartctl_info",
    "recovery_wizard",
    "inspect_image",
    "preflight_gpt_repair",
    "inspect_gpt_snapshot",
    "preview_gpt_plan",
    "preview_gpt_undo",
    "preview_batch_undo",
    "diagnose_batch_recovery",
    "diagnose_operation_recovery",
    "preview_gpt_init",
    "preview_fat32_format",
    "compare_images",
    "read_sector",
    "search_hex",
    "list_files",
    "file_extents",
    "check_image",
    "open_scan",
    "find_volumes",
    "deep_scan",
    "preflight_export",
    "close_scan",
    "list_streams",
    "preview_file",
    "check_allocation",
}


def test_snippets(tmp_path, monkeypatch):
    path = tmp_path / "测试 盘.img"
    sample(path)
    disk = inspect(path)
    config = json.loads(client_config(disk))["mcpServers"]["opendisk"]
    assert (
        config
        == tomllib.loads(client_config(disk, toml=True))["mcp_servers"]["opendisk"]
    )
    assert str(path) in config["args"] and "--image" not in client_config()
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "OpenDisk.exe"))
    assert json.loads(client_config())["mcpServers"]["opendisk"] == {
        "command": str(tmp_path / "OpenDisk-MCP.exe"),
        "args": [],
    }


def test_config_dialog(monkeypatch, tmp_path):
    wx = pytest.importorskip("wx")
    from opendisk import gui

    app = wx.GetApp() or wx.App(False)
    monkeypatch.setattr(gui.Frame, "reload", lambda self: None)
    frame = gui.Frame()
    path = tmp_path / "镜像.img"
    sample(path)
    frame.disk = inspect(path)

    def check(dialog):
        widgets = dialog.GetChildren()
        code = next(w for w in widgets if isinstance(w, wx.TextCtrl))
        allow = next(w for w in widgets if isinstance(w, wx.CheckBox))
        fmt = next(w for w in widgets if isinstance(w, wx.Choice))
        assert "--image" not in code.GetValue()
        allow.SetValue(True)
        fmt.SetSelection(1)
        fmt.GetEventHandler().ProcessEvent(
            wx.CommandEvent(wx.EVT_CHOICE.typeId, fmt.GetId())
        )
        args = tomllib.loads(code.GetValue())["mcp_servers"]["opendisk"]["args"]
        assert str(path) in args
        return wx.ID_CANCEL

    monkeypatch.setattr(wx.Dialog, "ShowModal", check)
    try:
        frame.mcp_config()
    finally:
        frame.Close()
        app.Yield()


async def exercise(command, args, path, original):
    from test_preview import fragmented_ntfs, fragmented_exfat

    images = [(fragmented_ntfs(), 51 * 512), (fragmented_exfat(), 26 * 512)]
    args = args + ["--image", str(path)]
    for i, (raw, _) in enumerate(images, 2):
        target = path.parent / f"stream{i}.img"
        target.write_bytes(raw)
        args.extend(["--image", str(target)])
    params = StdioServerParameters(command=command, args=args, cwd=path.parent)
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            hello = await session.initialize()
            assert hello.serverInfo.name == "OpenDisk"
            tools = (await session.list_tools()).tools
            assert {tool.name for tool in tools} == TOOLS
            for tool in tools:
                assert tool.annotations.readOnlyHint
                assert "path" not in tool.inputSchema["properties"]

            async def call(name, **params):
                if name not in ("list_sources", "list_devices"):
                    params.setdefault("source_id", "img-1")
                response = await session.call_tool(name, params)
                assert not response.isError, response.content
                assert response.structuredContent is not None
                return response.structuredContent

            result = await call("list_sources")
            assert result["images"][0]["source_id"] == "img-1"
            result = await call("inspect_image")
            assert result["partitions"][0]["offset"] == 512
            assert "55 AA" in (await call("read_sector", lba=0))["dump"]
            assert (await call("search_hex", pattern="55 AA"))["offset"] == 510
            miss = await call("search_hex", pattern="45 50 4f 52 54", max_bytes=4096)
            assert miss["next_start"] == 4092
            assert (
                await call(
                    "search_hex", pattern="45 50 4f 52 54", start=miss["next_start"]
                )
            )["found"]
            first = await call("list_files", part=1, limit=1)
            assert first["next_skip"] == 1
            second = await call("list_files", part=1, skip=1, limit=1)
            assert first["files"] != second["files"]
            (row,) = (await call("list_files", part=1, deleted_only=True))["files"]
            report = await call(
                "check_allocation", part=1, entry_offset=row["entry_offset"]
            )
            assert report["status"] == "partial" and report["free_clusters"] == 1
            result = await call(
                "preview_file", part=1, entry_offset=row["entry_offset"], length=16
            )
            assert result["deleted"] and result["bytes_read"] == 16
            assert result["engine"] == "pytsk3"
            for i, (raw, offset) in enumerate(images, 2):
                source_id = f"img-{i}"
                listing = await call("list_files", source_id=source_id)
                row = next(
                    row for row in listing["files"] if row["path"].endswith("test.bin")
                )
                assert row["entry_offset"] == offset
                result = await call(
                    "preview_file", source_id=source_id, entry_offset=offset, length=520
                )
                assert result["engine"] == "dissect.util"
                assert bytes.fromhex(result["hex"]) == b"a" * 512 + b"bbb" + bytes(5)
                assert (path.parent / f"stream{i}.img").read_bytes() == raw
            for name, bad in [
                ("read_sector", {"source_id": str(path), "lba": 0}),
                ("preview_file", {"entry_offset": 0, "length": 4097}),
                ("list_files", {"part": 1, "limit": 101}),
                ("search_hex", {"pattern": "FF", "max_bytes": 67108865}),
            ]:
                assert (
                    await session.call_tool(name, {"source_id": "img-1", **bad})
                ).isError
            assert original == path.read_bytes()
            # Replace the disposable fixture to verify stale-source refusal.
            path.write_bytes(b"changed")
            assert (
                await session.call_tool("read_sector", {"source_id": "img-1", "lba": 0})
            ).isError


async def default_scope(command, args, path):
    params = StdioServerParameters(command=command, args=args, cwd=path.parent)
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            sources = await session.call_tool("list_sources", {})
            assert sources.structuredContent["images"] == []
            for source in ("img-1", str(path)):
                assert (
                    await session.call_tool(
                        "read_sector", {"source_id": source, "lba": 0}
                    )
                ).isError


def test_stdio(tmp_path):
    path = tmp_path / "测试 磁盘.img"
    sample(path, partition=True)
    original = path.read_bytes()
    exe = os.getenv("OPENDISK_MCP_EXE")
    command, args = (
        (str(Path(exe).resolve()), [])
        if exe
        else (sys.executable, [str(ROOT / "start_mcp.py")])
    )
    eof = subprocess.run(
        [command, *args], input=b"", capture_output=True, timeout=45, check=True
    )
    assert eof.stdout == eof.stderr == b""
    asyncio.run(asyncio.wait_for(default_scope(command, args, path), timeout=45))
    asyncio.run(asyncio.wait_for(exercise(command, args, path, original), timeout=90))


def test_device_metadata_uses_mock_inventory(monkeypatch):
    from opendisk import backend
    from opendisk.mcp_server import create_server

    monkeypatch.setattr(backend, "inventory", lambda: ([], "synthetic"))
    result = asyncio.run(create_server().call_tool("list_devices", {}))
    assert result[1] == {"devices": [], "warning": "synthetic"}
