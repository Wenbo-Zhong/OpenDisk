"""GPT copy health is visible separately from recovery and layout selection."""
import asyncio
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import zlib

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from opendisk.image import inspect
from test_layouts import dual


def correct_header(raw, n, lba):
    h = memoryview(raw)[lba*n:lba*n+92]
    h[16:20] = bytes(4)
    struct.pack_into("<I", h, 16, zlib.crc32(h))


@pytest.mark.parametrize("n", [512, 4096])
@pytest.mark.parametrize("mode", ["ok", "header", "array", "missing", "layout", "conflict", "both_bad"])
def test_copy_health(tmp_path, n, mode):
    raw = dual(n)
    if mode in ("header", "both_bad"):
        raw[n+16] ^= 1
    if mode in ("array", "both_bad"):
        raw[(2 if mode == "array" else 127-16384//n)*n+88] ^= 1
    if mode == "missing":
        raw[127*n] ^= 1
    if mode == "layout":
        struct.pack_into("<Q", raw, n+40, 0)
        correct_header(raw,n,1)
    if mode == "conflict":
        raw[127*n+56] ^= 1
        correct_header(raw,n,127)
    path = tmp_path / "gpt.img"
    path.write_bytes(raw)
    disk = inspect(path, n)
    h = disk.gpt_health
    a,b = h["primary"],h["backup"]
    assert a["lba"] == 1 and b["lba"] == 127
    expected = {"ok":(True,True,True,True,"both"), "header":(False,None,False,None,"backup"), "array":(True,False,False,None,"backup"), "missing":(True,True,True,None,"primary"), "layout":(True,None,False,None,"backup"), "conflict":(True,True,True,False,None), "both_bad":(False,None,False,None,None)}[mode]
    assert (a["header_crc"],a["array_crc"],a["layout_valid"],h["mirror_agreement"],h["layout_source"]) == expected
    assert bool(disk.parts) == (h["layout_source"] is not None)
    if mode == "missing":
        assert b["signature"] is False and b["header_crc"] is None and b["array_crc"] is None
    if mode == "both_bad":
        assert b["header_crc"] is True and b["array_crc"] is False
    assert path.read_bytes() == raw


def test_copy_health_entrypoints(tmp_path, monkeypatch):
    path = tmp_path / "gpt.img"
    raw=dual(512)
    raw[512+16] ^= 1
    path.write_bytes(raw)
    disk = inspect(path)
    expected = disk.gpt_health
    cli = subprocess.check_output([sys.executable,"-X","utf8","-m","opendisk","image",str(path)])
    assert json.loads(cli)["gpt_health"] == expected
    exe=os.environ.get("OPENDISK_MCP_EXE")
    command = exe or sys.executable
    args = [] if exe else ["-m", "opendisk.mcp_server"]
    async def check():
        async with stdio_client(StdioServerParameters(command=command,args=args+["--image",str(path)],cwd=Path(__file__).resolve().parents[1])) as (reader,writer):
            async with ClientSession(reader,writer) as session:
                await session.initialize()
                result=await session.call_tool("inspect_image",{"source_id":"img-1"})
                assert not result.isError
                assert result.structuredContent["gpt_health"] == expected
    asyncio.run(check())
    wx=pytest.importorskip("wx")
    from opendisk import gui
    app=wx.GetApp() or wx.App(False)
    monkeypatch.setattr(gui.Frame,"reload",lambda self:None)
    frame=gui.Frame()
    try:
        frame.disks=[disk]
        frame.sources.rebuild()
        frame.select(0)
        labels=[w.GetLabel() for w in frame.details.GetChildren() if isinstance(w,wx.StaticText)]
        for x in ("GPT 主表","GPT 备份表","表头 CRC","分区项 CRC","未检查","布局无效","布局有效","布局来源"):
            assert x in labels
    finally:
        frame.Close()
        app.Yield()
    assert path.read_bytes()==raw
